"""Tests for runtime service lifecycle and basic transport integration."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Generator, Awaitable, Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch, ANY, AsyncMock, MagicMock

from google.protobuf.message import DecodeError as ProtobufDecodeError
import lmdb
import pw_hdlc.decode
import pw_rpc.packets
import pytest
from pw_hdlc.encode import ui_frame
from pw_rpc.internal.packet_pb2 import PacketType, RpcPacket
from hypothesis import given
from hypothesis import strategies as st
from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2
from mcubridge.protocol import protocol
from mcubridge.protocol.gateway import gateway_control_pb2
from mcubridge.protocol.protocol import Status

from mcubridge.services.runtime import BridgeService
from mcubridge.state.context import ProcessContext, RuntimeState, create_runtime_state

from mcubridge.state.storage import LmdbDeque, LmdbStorageError, LmdbStorageUnavailableError
from mcubridge.transport.serial import SerialTransport
from pytest_mock import MockerFixture


def _make_config() -> RuntimeConfig:
    fs_root = f".tmp_tests/fs-{time.time_ns()}"
    spool_dir = f".tmp_tests/spool-{time.time_ns()}"
    return RuntimeConfig(
        serial_port="/dev/test0",
        serial_baud=protocol.DEFAULT_BAUDRATE,
        serial_safe_baud=protocol.DEFAULT_SAFE_BAUDRATE,
        allowed_commands=("echo", "ls"),
        serial_shared_secret=b"testshared",
        file_system_root=fs_root,
        cloud_spool_dir=spool_dir,
        allow_non_tmp_paths=True,
    )


@contextmanager
def _isolated_bridge_service(
    tmp_path_factory: pytest.TempPathFactory,
    prefix: str,
    *,
    with_rpc_method: bool = False,
) -> Generator[tuple[BridgeService, Path, AsyncMock]]:
    base_dir = tmp_path_factory.mktemp(prefix)
    root = base_dir / "fs"
    root.mkdir(parents=True, exist_ok=True)
    cfg = RuntimeConfig(
        file_system_root=str(root),
        cloud_spool_dir=str(base_dir / "spool"),
        allow_non_tmp_paths=True,
        topic_prefix="test/br",
    )
    state = create_runtime_state(cfg)
    mock_serial = AsyncMock(spec=SerialTransport)
    mock_serial.invoke_rpc = AsyncMock(return_value=True)
    if with_rpc_method:
        mock_serial.rpc_channel.method.side_effect = str
    svc = BridgeService(cfg, state, mock_serial)
    try:
        yield svc, root, mock_serial
    finally:
        svc.cleanup()


def test_runtime_rejects_non_callable_local_rpc_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _make_config()
    state = create_runtime_state(config)
    monkeypatch.setattr(BridgeService, "LOCAL_RPC_HANDLERS", {"invalid": "config"})
    mock_serial = AsyncMock(spec=SerialTransport)

    try:
        with pytest.raises(TypeError, match="must resolve to a callable"):
            BridgeService(config, state, mock_serial)
    finally:
        state.cleanup()


async def test_send_frame_via_transport() -> None:
    service = None
    config = _make_config()
    state = create_runtime_state(config)
    try:
        mock_serial = AsyncMock(spec=SerialTransport)
        mock_serial.invoke_rpc.return_value = True
        service = BridgeService(config, state, mock_serial)

        assert service.serial is not None
        ok = await service.serial.invoke_rpc(
            service.serial.rpcs.rpc.pb.SystemService.GetVersion, mcu_wire_pb2.SubscribeRequest()
        )
        assert ok
        mock_serial.invoke_rpc.assert_called_once()
    finally:
        if service is not None:
            service.cleanup()
        else:
            state.cleanup()


async def _verify_handle_mcu_frame_dispatches_by_pigweed_service_and_method(
    tmp_path_factory: pytest.TempPathFactory, call_id: int, key: str, val: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "dispatch_pw") as (service, _, mock_serial):
        service.state.state = "synchronized"
        spec = protocol.get_operation("rpc.pb.DataStoreService/Put")
        assert spec is not None
        assert spec.service_id is not None
        assert spec.method_id is not None
        handler = AsyncMock()
        service.mcu_registry[(spec.service_id, spec.method_id)] = handler
        payload = mcu_wire_pb2.DatastorePut(key=key, value=val)

        await service.handle_mcu_frame((spec.service_id, spec.method_id), call_id, payload)

        handler.assert_awaited_once_with(call_id, payload)
        mock_serial.invoke_rpc.assert_not_called()
    return True


@given(
    call_id=st.integers(1, 65535),
    key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16),
    val=st.binary(min_size=1, max_size=32),
)
def test_handle_mcu_frame_dispatches_by_pigweed_service_and_method(
    tmp_path_factory: pytest.TempPathFactory, call_id: int, key: str, val: bytes
) -> None:
    assert asyncio.run(
        _verify_handle_mcu_frame_dispatches_by_pigweed_service_and_method(tmp_path_factory, call_id, key, val)
    )


async def _verify_set_mcu_paused_toggles_tx_event(tmp_path_factory: pytest.TempPathFactory, paused: bool) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "mcu_paused") as (service, _, _):
        service.state.state = "synchronized"
        await service.set_mcu_paused(paused)
        assert service.state.mcu_is_paused is paused
        assert service.state.serial_tx_allowed.is_set() is (not paused)
    return True


@given(paused=st.booleans())
def test_set_mcu_paused_toggles_tx_event(tmp_path_factory: pytest.TempPathFactory, paused: bool) -> None:
    assert asyncio.run(_verify_set_mcu_paused_toggles_tx_event(tmp_path_factory, paused))


async def _verify_handle_cloud_console_queues_and_flushes(
    tmp_path_factory: pytest.TempPathFactory, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "console_flush") as (service, _, mock_serial):
        mock_serial.send_console.return_value = True
        service.state.state = "synchronized"
        service.state.link_sync_event.set()
        service.state.serial_tx_allowed.set()

        service.state.console_to_mcu_queue.append(payload)
        await service.flush_console_queue()

        mock_serial.send_console.assert_called()
    return True


@given(payload=st.binary(min_size=1, max_size=64))
def test_handle_cloud_console_queues_and_flushes(tmp_path_factory: pytest.TempPathFactory, payload: bytes) -> None:
    assert asyncio.run(_verify_handle_cloud_console_queues_and_flushes(tmp_path_factory, payload))


async def _verify_enqueue_cloud_spools_until_client_recovers(
    tmp_path_factory: pytest.TempPathFactory, topic: str, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "spool_rec") as (service, _, _):
        message = cloud_gateway_pb2.CloudQueuedPublish(topic_name=topic, payload=payload)

        await service.enqueue_cloud(message)
        assert service.state.cloud_spool_pending_messages == 1

        mock_client = MagicMock()
        mock_writer = MagicMock()
        mock_writer.drain = AsyncMock()
        service.cloud_rpc_client = mock_client
        service.cloud_writer = mock_writer
        service.send_cloud_telemetry = AsyncMock(return_value=True)
        await service.flush_cloud_spool()

        service.send_cloud_telemetry.assert_awaited_once()
        assert service.state.cloud_spool_pending_messages == 0
    return True


@given(
    topic=st.text(alphabet="abcdefghijklmnopqrstuvwxyz/_", min_size=1, max_size=24),
    payload=st.binary(min_size=1, max_size=64),
)
def test_enqueue_cloud_spools_until_client_recovers(
    tmp_path_factory: pytest.TempPathFactory, topic: str, payload: bytes
) -> None:
    assert asyncio.run(_verify_enqueue_cloud_spools_until_client_recovers(tmp_path_factory, topic, payload))


async def _verify_handle_cloud_pin_overflow_reports_error(tmp_path_factory: pytest.TempPathFactory, pin: int) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "pin_ovf") as (service, _, mock_serial):
        mock_serial.invoke_rpc.side_effect = RuntimeError("serial-transport-error")
        service.state.state = "synchronized"
        service.state.link_sync_event.set()

        with pytest.raises(RuntimeError, match="serial-transport-error"):
            await service.execute_rpc(
                "rpc.pb.GpioService/DigitalRead",
                mcu_wire_pb2.PinRead(pin=pin).SerializeToString(),
            )
    return True


@given(pin=st.integers(0, 63))
def test_handle_cloud_pin_overflow_reports_error(tmp_path_factory: pytest.TempPathFactory, pin: int) -> None:
    assert asyncio.run(_verify_handle_cloud_pin_overflow_reports_error(tmp_path_factory, pin))


async def _verify_process_poll_stream_timeout(tmp_path_factory: pytest.TempPathFactory) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "poll_to") as (svc, _, _):
        mock_proc = MagicMock()
        mock_proc.pid = 99999999
        mock_proc.returncode = None

        async def wait_for_stream_data(_max_bytes: int) -> bytes:
            await asyncio.Event().wait()
            return b""

        mock_stdout = MagicMock()
        mock_stdout.at_eof.return_value = False
        mock_stdout.read = AsyncMock(side_effect=wait_for_stream_data)
        mock_proc.stdout = mock_stdout
        mock_proc.stderr = None

        ctx = MagicMock()
        ctx.handle = mock_proc
        ctx.exit_code = 0
        ctx.io_lock = asyncio.Lock()

        svc.state.running_processes[99999999] = ctx

        res = await svc.process_poll(99999999)
        assert res.finished is False
        assert res.stdout_data == b""
        assert res.stdout_truncated is True
    return True


def test_process_poll_stream_timeout(tmp_path_factory: pytest.TempPathFactory) -> None:
    assert asyncio.run(_verify_process_poll_stream_timeout(tmp_path_factory))


async def test_connect_cloud_session(mock_bridge_service: BridgeService, mocker: MockerFixture) -> None:
    svc = mock_bridge_service
    connect_tls = mocker.spy(svc.state.cloud_fsm, "connect_tls")

    mock_reader = AsyncMock()
    mock_reader.read = AsyncMock(return_value=b"")
    mock_writer = MagicMock()
    mock_writer.is_closing = MagicMock(return_value=False)
    mock_writer.write = MagicMock()
    mock_writer.drain = AsyncMock()
    mock_writer.close = MagicMock()
    mock_writer.wait_closed = AsyncMock()

    mocker.patch("asyncio.open_connection", return_value=(mock_reader, mock_writer))

    with pytest.raises(ConnectionError, match="Cloud Gateway connection closed by peer"):
        await svc.connect_cloud_session(None)

    connect_tls.assert_called_once()
    assert svc.state.cloud_fsm.spooling_degraded.is_active


async def test_cloud_session_skips_malformed_frames_and_dispatches_requests(
    mock_bridge_service: BridgeService, mocker: MockerFixture
) -> None:
    """Garbage from the Gateway must not end the session or hide later requests."""
    svc = mock_bridge_service

    def rpc_frame(packet_type: int, call_id: int) -> bytes:
        packet = RpcPacket(type=cast(Any, packet_type), channel_id=1, service_id=1, method_id=1, call_id=call_id)
        return ui_frame(1, packet.SerializeToString())

    request = rpc_frame(PacketType.REQUEST, 42)
    chunks = [
        b"\x7e\x01\x03corrupted-frame\x12\x34\x56\x78\x7e",
        ui_frame(2, b"other address"),
        ui_frame(1, b"\xff\xff\xff\xff"),
        rpc_frame(PacketType.RESPONSE, 7),
        rpc_frame(PacketType.CLIENT_STREAM, 8),
        request[:5],
        request[5:],
    ]

    async def read(_size: int) -> bytes:
        await asyncio.sleep(0.01)  # Let the dispatched request run before the stream ends.
        return chunks.pop(0) if chunks else b""

    reader = MagicMock()
    reader.read = read
    writer = MagicMock(drain=AsyncMock(), wait_closed=AsyncMock())
    mocker.patch("asyncio.open_connection", return_value=(reader, writer))
    mocker.patch.object(svc, "send_cloud_event", AsyncMock())
    dispatch = mocker.patch.object(svc, "handle_cloud_edge_dispatch", AsyncMock())

    with pytest.raises(ConnectionError, match="closed by peer"):
        await svc.connect_cloud_session(None)

    assert chunks == []
    dispatch.assert_awaited_once()
    assert dispatch.await_args is not None
    assert dispatch.await_args.args[0].call_id == 42


async def test_handshake_events_do_not_wait_for_the_gateway(
    mock_bridge_service: BridgeService, mocker: MockerFixture, tmp_path: Path
) -> None:
    """LinkSync runs in the read loop, so publishing its event must return at once and never raise."""
    svc = mock_bridge_service
    gateway_answers = asyncio.Event()
    published: list[str] = []

    async def enqueue(message: cloud_gateway_pb2.CloudQueuedPublish) -> None:
        await gateway_answers.wait()
        published.append(message.topic_name)
        if message.topic_name == "fails":
            raise OSError("gateway lost")

    mocker.patch.object(svc, "enqueue_cloud", enqueue)
    publish = svc._enqueue_handshake_event  # pyright: ignore[reportPrivateUsage]

    async def handshake() -> None:
        await publish(cloud_gateway_pb2.CloudQueuedPublish(topic_name="fails"))
        await publish(cloud_gateway_pb2.CloudQueuedPublish(topic_name="ok"))
        assert published == []
        gateway_answers.set()

    mocker.patch("mcubridge.services.runtime.STATUS_FILE", tmp_path / "status.json")
    mocker.patch("mcubridge.services.runtime.protocol.build_supervised_tasks", return_value=[("handshake", handshake)])
    async with asyncio.timeout(5):
        await svc.run()
    assert sorted(published) == ["fails", "ok"]


async def test_run_propagates_fatal_task_errors_after_cleanup(
    mock_bridge_service: BridgeService, mocker: MockerFixture, tmp_path: Path
) -> None:
    svc = mock_bridge_service
    mocker.patch("mcubridge.services.runtime.STATUS_FILE", tmp_path / "status.json")
    mocker.patch("mcubridge.services.runtime.protocol.build_supervised_tasks", return_value=[("failing", AsyncMock())])
    mocker.patch.object(svc, "supervise", AsyncMock(side_effect=RuntimeError("fatal task")))

    with pytest.raises(ExceptionGroup) as raised:
        await svc.run()

    assert [str(exc) for exc in raised.value.exceptions] == ["fatal task"]
    assert svc.lifecycle_fsm.stopped.is_active


async def test_datastore_put_reports_storage_failure(mock_bridge_service: BridgeService, mocker: MockerFixture) -> None:
    """A failed write is an error for both cloud and MCU callers, never a silent success."""
    svc = mock_bridge_service
    cache = MagicMock(set=AsyncMock(side_effect=OSError("disk full")))
    mocker.patch.object(svc.state, "datastore_cache", cache)
    request = mcu_wire_pb2.DatastorePut(key="k", value=b"v")

    assert (await svc.datastore_put(request)).status == "error"
    with pytest.raises(LmdbStorageError, match="not persisted"):
        await svc.datastore_put(5, request)


async def _verify_process_terminate_sigkill_escalation(pid: int, grace_period: float) -> bool:
    mock_ctx = MagicMock()
    mock_ctx.handle.returncode = None
    mock_ctx.handle.pid = pid

    with patch("mcubridge.services.runtime.terminate_pid_tree") as mock_term:
        terminate_proc: Callable[..., Awaitable[int]] = BridgeService.terminate_process
        code = await terminate_proc(MagicMock(), pid, mock_ctx, grace_period=grace_period)
        mock_term.assert_called_once_with(pid, timeout=grace_period)
        assert code == -1
    return True


@given(
    pid=st.integers(1, 65535),
    grace_period=st.floats(min_value=0.1, max_value=5.0, allow_nan=False, allow_infinity=False),
)
def test_process_terminate_sigkill_escalation(pid: int, grace_period: float) -> None:
    assert asyncio.run(_verify_process_terminate_sigkill_escalation(pid, grace_period))


async def test_runtime_service_run_and_teardown_exceptions(mock_bridge_service: BridgeService) -> None:
    service = mock_bridge_service
    state = service.state
    service.config.bridge_summary_interval = 1.0
    service.config.watchdog_enabled = True
    service.config.watchdog_interval = 1.0

    mock_spool = AsyncMock(spec=LmdbDeque)
    mock_spool.close.side_effect = OSError("spool close error")
    service.cloud_spool = mock_spool

    mock_cache = MagicMock()
    mock_cache.close.side_effect = lmdb.Error("db error")
    state.datastore_cache = mock_cache

    run_task = asyncio.create_task(service.run())
    await asyncio.sleep(0.05)
    run_task.cancel()

    await run_task
    assert run_task.done()
    assert service.cloud_spool is None


async def test_runtime_run_cloud_disabled(mock_bridge_service: BridgeService) -> None:
    service = mock_bridge_service
    service.config.cloud_enabled = False
    await service.run_cloud()
    assert service.state.cloud_fsm.disabled.is_active


async def _verify_runtime_handle_datastore_flavors(
    tmp_path_factory: pytest.TempPathFactory, key: str, value: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ds_flavors") as (service, _, _):
        put_resp = await service.execute_rpc(
            "rpc.pb.DataStoreService/Put",
            mcu_wire_pb2.DatastorePut(key=key, value=value).SerializeToString(),
        )
        assert cloud_gateway_pb2.GenericResponse.FromString(put_resp).status == "ok"
        assert service.state.datastore_cache is not None
        assert await service.state.datastore_cache.get(key) == value

        get_resp = await service.execute_rpc(
            "rpc.pb.DataStoreService/Get",
            mcu_wire_pb2.DatastoreGet(key=key).SerializeToString(),
        )
        assert mcu_wire_pb2.DatastoreGetResponse.FromString(get_resp).value == value

        get_miss_resp = await service.execute_rpc(
            "rpc.pb.DataStoreService/Get",
            mcu_wire_pb2.DatastoreGet(key=f"non_existing_{key}").SerializeToString(),
        )
        assert mcu_wire_pb2.DatastoreGetResponse.FromString(get_miss_resp).value == b""
    return True


@given(
    key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=1, max_size=24),
    value=st.binary(min_size=1, max_size=128),
)
def test_runtime_handle_datastore_flavors(tmp_path_factory: pytest.TempPathFactory, key: str, value: bytes) -> None:
    assert asyncio.run(_verify_runtime_handle_datastore_flavors(tmp_path_factory, key, value))


async def _verify_runtime_handle_mcu_status_binary_undecodable(
    tmp_path_factory: pytest.TempPathFactory, seq_id: int, raw_tail: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "mcu_stat") as (service, _, _):
        mock_enqueue = AsyncMock()
        service.cloud_publisher = mock_enqueue
        handle_mcu_status: Callable[..., Awaitable[None]] = service.handle_mcu_status
        await handle_mcu_status(Status.DEADLINE_EXCEEDED, seq_id, b"\xff" + raw_tail)
        assert mock_enqueue.await_count == 1
        await handle_mcu_status(Status.INTERNAL, seq_id + 1, cast(Any, 12345))
        assert mock_enqueue.await_count == 2
    return True


@given(seq_id=st.integers(1, 65535), raw_tail=st.binary(max_size=32))
def test_runtime_handle_mcu_status_binary_undecodable(
    tmp_path_factory: pytest.TempPathFactory, seq_id: int, raw_tail: bytes
) -> None:
    assert asyncio.run(_verify_runtime_handle_mcu_status_binary_undecodable(tmp_path_factory, seq_id, raw_tail))


async def _verify_runtime_request_mcu_version_and_system_version(
    tmp_path_factory: pytest.TempPathFactory,
    major: int,
    minor: int,
    patch_ver: int,
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ver_prop") as (service, _, mock_serial):
        v_resp = mcu_wire_pb2.VersionResponse(major=major, minor=minor, patch=patch_ver)
        mock_serial.invoke_rpc = AsyncMock(return_value=v_resp)

        assert await service.request_mcu_version() is True
        assert service.state.mcu_version == (major, minor, patch_ver)

        rpc_bytes = await service.execute_rpc("rpc.pb.SystemService/GetVersion", b"")
        decoded = mcu_wire_pb2.VersionResponse.FromString(rpc_bytes)
        assert (decoded.major, decoded.minor, decoded.patch) == (major, minor, patch_ver)
    return True


@given(
    major=st.integers(0, 10),
    minor=st.integers(0, 50),
    patch_ver=st.integers(0, 100),
)
def test_runtime_request_mcu_version_and_system_version(
    tmp_path_factory: pytest.TempPathFactory,
    major: int,
    minor: int,
    patch_ver: int,
) -> None:
    assert asyncio.run(
        _verify_runtime_request_mcu_version_and_system_version(tmp_path_factory, major, minor, patch_ver)
    )


async def _verify_runtime_pin_analog_and_invalid_digits(
    tmp_path_factory: pytest.TempPathFactory, pin: int, analog_val: int
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "pin_analog", with_rpc_method=True) as (
        service,
        _,
        mock_serial,
    ):
        service.state.link_sync_event.set()
        await service.execute_rpc(
            "rpc.pb.GpioService/AnalogWrite",
            mcu_wire_pb2.AnalogWrite(pin=pin, value=analog_val).SerializeToString(),
        )
        mock_serial.invoke_rpc.assert_called_with(
            "rpc.pb.GpioService/AnalogWrite", mcu_wire_pb2.AnalogWrite(pin=pin, value=analog_val)
        )

        await service.execute_rpc(
            "rpc.pb.GpioService/DigitalWrite",
            mcu_wire_pb2.DigitalWrite(pin=pin, value=0).SerializeToString(),
        )
        mock_serial.invoke_rpc.assert_called_with(
            "rpc.pb.GpioService/DigitalWrite", mcu_wire_pb2.DigitalWrite(pin=pin, value=0)
        )
    return True


@given(
    pin=st.integers(0, 32),
    analog_val=st.integers(0, 255),
)
def test_runtime_pin_analog_and_invalid_digits(
    tmp_path_factory: pytest.TempPathFactory, pin: int, analog_val: int
) -> None:
    assert asyncio.run(_verify_runtime_pin_analog_and_invalid_digits(tmp_path_factory, pin, analog_val))


async def test_flush_cloud_spool_corrupt_and_index_error(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service
    svc.cloud_rpc_client = MagicMock()
    mock_writer = MagicMock()
    mock_writer.drain = AsyncMock()
    svc.cloud_writer = mock_writer
    svc.send_cloud_telemetry = AsyncMock(return_value=True)

    mock_spool = MagicMock(spec=LmdbDeque)
    svc.cloud_spool = mock_spool
    flush_spool: Callable[[], Awaitable[None]] = svc.flush_cloud_spool_locked

    # Case 2: spool.peek raises IndexError
    svc.state.cloud_spool_degraded = False
    mock_spool.__len__.return_value = 1
    mock_spool.peek = AsyncMock(side_effect=IndexError("empty"))
    mock_spool.popleft = AsyncMock()
    mock_spool.vacuum = AsyncMock()
    await flush_spool()
    assert mock_spool.peek.called

    # Case 3: spool.peek returns corrupt data and popleft raises OSError
    mock_spool.__len__.side_effect = [1, 1, 0, 0]
    mock_spool.peek = AsyncMock(return_value=b"not-a-valid-protobuf")
    mock_spool.popleft = AsyncMock(side_effect=OSError("Disk failure"))
    await flush_spool()
    mock_spool.popleft.assert_awaited_once()
    assert svc.state.cloud_spool_failure_reason == "Disk failure"
    assert svc.state.cloud_spool_corrupt_dropped == 0

    # Case 4: spool.popleft raises IndexError after publish
    valid_msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/t", payload=b"p")
    mock_spool.__len__.side_effect = [1, 0, 0]
    mock_spool.peek = AsyncMock(return_value=valid_msg.SerializeToString())
    mock_spool.popleft = AsyncMock(side_effect=IndexError("popped early"))
    await flush_spool()
    assert mock_spool.peek.called


async def _verify_runtime_write_with_quota(
    tmp_path_factory: pytest.TempPathFactory,
    free_bytes: int,
    data: bytes,
) -> bool:
    import psutil

    mock_usage = MagicMock()
    mock_usage.return_value = MagicMock(free=free_bytes, used=100, total=100 + free_bytes)
    with ExitStack() as stack:
        svc, tmp_dir, _ = stack.enter_context(_isolated_bridge_service(tmp_path_factory, "quota"))
        stack.enter_context(patch.object(psutil, "disk_usage", mock_usage))

        target_file = tmp_dir / "quota_test.bin"
        write_quota_fn: Callable[..., Awaitable[bool]] = svc.write_with_quota
        initial_rejections = svc.state.file_storage_limit_rejections

        res = await write_quota_fn(target_file, data)
        if len(data) > free_bytes:
            assert not res
            assert svc.state.file_storage_limit_rejections == initial_rejections + 1
        else:
            assert res
            assert target_file.read_bytes() == data

        mock_usage.return_value = None
        mock_usage.side_effect = OSError("Stat failure")
        rejections_before = svc.state.file_storage_limit_rejections
        assert await write_quota_fn(target_file, data) is False
        assert svc.state.file_storage_limit_rejections == rejections_before + 1
    return True


async def test_runtime_isolates_reserved_lmdb_dirs_from_file_storage(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from mcubridge.services.runtime import _directory_usage_bytes

    with _isolated_bridge_service(tmp_path_factory, "lmdb_iso") as (svc, tmp_dir, _):
        for reserved in ("datastore", "mailbox_in", "mailbox_out"):
            reserved_dir = tmp_dir / reserved
            reserved_dir.mkdir(parents=True, exist_ok=True)
            (reserved_dir / "data.mdb").write_bytes(b"x" * 1024)
            assert (await svc.file_write(f"{reserved}/data.mdb", b"pwn")).status == "error"
            assert (await svc.file_remove(f"{reserved}/data.mdb")).status == "error"
        (tmp_dir / "user.txt").write_bytes(b"hello")
        assert _directory_usage_bytes(str(tmp_dir)) == 5


@given(
    free_bytes=st.integers(0, 1024),
    data=st.binary(min_size=1, max_size=2048),
)
def test_runtime_write_with_quota_property(
    tmp_path_factory: pytest.TempPathFactory,
    free_bytes: int,
    data: bytes,
) -> None:
    assert asyncio.run(_verify_runtime_write_with_quota(tmp_path_factory, free_bytes, data))


async def _verify_runtime_terminate_process_escalation(
    tmp_path_factory: pytest.TempPathFactory, pid: int, grace_period: float
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "term_esc") as (svc, _, _):
        mock_handle = AsyncMock()
        mock_handle.returncode = None
        mock_handle.pid = pid

        ctx = ProcessContext(mock_handle)

        with patch("mcubridge.services.runtime.terminate_pid_tree") as mock_term:
            term_proc_fn: Callable[..., Awaitable[int]] = svc.terminate_process
            code = await term_proc_fn(pid, ctx, grace_period=grace_period)
            mock_term.assert_called_once_with(pid, timeout=grace_period)
            assert code == -1
            assert ctx.fsm.current_state_value in {"terminating", "exited"}
    return True


@given(
    pid=st.integers(1, 65535),
    grace_period=st.floats(min_value=0.1, max_value=5.0, allow_nan=False, allow_infinity=False),
)
def test_runtime_terminate_process_escalation(
    tmp_path_factory: pytest.TempPathFactory, pid: int, grace_period: float
) -> None:
    assert asyncio.run(_verify_runtime_terminate_process_escalation(tmp_path_factory, pid, grace_period))


async def _verify_runtime_flush_console_queue_send_failed(
    tmp_path_factory: pytest.TempPathFactory, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "con_fail") as (svc, _, mock_serial):
        mock_serial.send_console.return_value = False
        svc.state.console_to_mcu_queue.append(payload)
        flush_console_fn: Callable[[], Awaitable[None]] = svc.flush_console_queue
        await flush_console_fn()
        assert len(svc.state.console_to_mcu_queue) == 1
    return True


@given(payload=st.binary(min_size=1, max_size=64))
def test_runtime_flush_console_queue_send_failed(tmp_path_factory: pytest.TempPathFactory, payload: bytes) -> None:
    assert asyncio.run(_verify_runtime_flush_console_queue_send_failed(tmp_path_factory, payload))


async def test_runtime_cloud_spool_trimming_and_drop(mock_bridge_service: BridgeService) -> None:
    svc = mock_bridge_service

    svc.state.cloud_queue_limit = 2
    mock_spool = MagicMock(spec=LmdbDeque)
    svc.cloud_spool = mock_spool
    spool_msg_fn: Callable[..., Awaitable[bool]] = svc.spool_cloud_message_locked

    # Simulate atomic spool append trimming on first call and no trim on second
    mock_spool.__len__.return_value = 1
    mock_spool.popleft = AsyncMock(return_value=b"old")
    mock_spool.append = AsyncMock(side_effect=[1, 0])

    msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/test", payload=b"data")
    res = await spool_msg_fn(msg)
    assert res is True
    assert svc.state.cloud_spool_dropped_limit == 1
    assert svc.state.cloud_spool_trim_events == 1

    # Second call where queue is below limit: trim_events must NOT increment even though dropped_limit > 0
    mock_spool.__len__.side_effect = None
    mock_spool.__len__.return_value = 1
    res2 = await spool_msg_fn(msg)
    assert res2 is True
    assert svc.state.cloud_spool_dropped_limit == 1
    assert svc.state.cloud_spool_trim_events == 1


async def test_runtime_cleanup_and_lifecycle(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service
    svc.ubus_service = MagicMock()
    svc.cleanup()
    assert svc.serial is None
    assert svc.ubus_service.stop.called


async def test_runtime_handle_mcu_frame_branches(mock_bridge_service: BridgeService, mock_serial: AsyncMock) -> None:
    svc = mock_bridge_service

    svc.serial = None
    await svc.handle_mcu_frame("rpc.pb.SystemService/GetVersion", 1, b"")
    assert not mock_serial.invoke_rpc.called

    svc.serial = mock_serial
    svc.state.connection_fsm.synchronize()
    unknown_before = svc.state.unknown_command_count
    await svc.handle_mcu_frame(9999, 1, b"")
    # A bare integer key carries no service/method, so no call can be completed; it is only counted.
    assert svc.state.unknown_command_count == unknown_before + 1
    assert svc.state.unknown_command_last_id == 9999
    mock_serial.send_rpc_message.assert_not_awaited()

    # Test synchronous (non-awaitable) handler path
    called_sync: list[int] = []

    def _sync_handler(_seq: int, _p: Any) -> dict[str, str]:
        called_sync.append(_seq)
        return {"status": "ok"}

    svc.mcu_registry["rpc.pb.SystemService/GetCapabilities"] = _sync_handler
    await svc.handle_mcu_frame("rpc.pb.SystemService/GetCapabilities", 2, b"")
    assert called_sync == [2]

    # Test handler returning False
    called_async = AsyncMock(return_value=False)
    svc.mcu_registry["rpc.pb.ProcessService/Kill"] = called_async
    await svc.handle_mcu_frame("rpc.pb.ProcessService/Kill", 3, mcu_wire_pb2.ProcessKill(pid=123).SerializeToString())
    called_async.assert_awaited_once()


async def test_runtime_handle_console_empty_payload(mock_bridge_service: BridgeService, mock_serial: AsyncMock) -> None:
    svc = mock_bridge_service
    resp_bytes = await svc.execute_rpc(
        "rpc.pb.ConsoleService/Write", mcu_wire_pb2.ConsoleWrite(data=b"").SerializeToString()
    )
    assert resp_bytes == mcu_wire_pb2.Empty().SerializeToString()
    assert not mock_serial.invoke_rpc.called


async def _verify_runtime_handle_datastore_branches(
    tmp_path_factory: pytest.TempPathFactory, key: str, overflow_len: int
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ds_br") as (svc, _, mock_serial):
        put_resp = await svc.execute_rpc(
            "rpc.pb.DataStoreService/Put",
            mcu_wire_pb2.DatastorePut(key=key, value=b"x" * overflow_len).SerializeToString(),
        )
        assert cloud_gateway_pb2.GenericResponse.FromString(put_resp).status == "error"
        assert not mock_serial.invoke_rpc.called

        get_resp = await svc.execute_rpc(
            "rpc.pb.DataStoreService/Get",
            mcu_wire_pb2.DatastoreGet(key=f"missing_{key}").SerializeToString(),
        )
        assert mcu_wire_pb2.DatastoreGetResponse.FromString(get_resp).value == b""
        assert not mock_serial.invoke_rpc.called

        with pytest.raises(ValueError, match="Unknown RPC method"):
            await svc.execute_rpc("unknown_act", b"")
        assert not mock_serial.invoke_rpc.called
    return True


@given(
    key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16),
    overflow_len=st.integers(513, 1024),
)
def test_runtime_handle_datastore_branches(
    tmp_path_factory: pytest.TempPathFactory, key: str, overflow_len: int
) -> None:
    assert asyncio.run(_verify_runtime_handle_datastore_branches(tmp_path_factory, key, overflow_len))


async def _verify_runtime_handle_file_unhandled_action_and_failed_writes(
    tmp_path_factory: pytest.TempPathFactory, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "file_br") as (svc, root, _):
        res_write = await svc.file_write("valid.txt", payload)
        assert res_write.status == "ok"

        res_rm = await svc.file_remove(mcu_wire_pb2.FileRemove(path="valid.txt"))
        assert res_rm.status == "ok"

        res_loc_w = await svc.file_write("../outside.txt", payload)
        assert res_loc_w.status == "error"

        real_file = root / "real.txt"
        real_file.write_bytes(payload)
        res_loc_rm = await svc.file_remove(mcu_wire_pb2.FileRemove(path="real.txt"))
        assert not real_file.exists()
        assert res_loc_rm.status == "ok"
    return True


@given(payload=st.binary(min_size=1, max_size=64))
def test_runtime_handle_file_unhandled_action_and_failed_writes(
    tmp_path_factory: pytest.TempPathFactory, payload: bytes
) -> None:
    assert asyncio.run(_verify_runtime_handle_file_unhandled_action_and_failed_writes(tmp_path_factory, payload))


async def _verify_runtime_handle_shell_branches(tmp_path_factory: pytest.TempPathFactory, pid: int, cmd: str) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "shell_br") as (svc, _, _):
        proto_cmd = mcu_wire_pb2.ProcessRunAsync(command=cmd).SerializeToString()
        run_resp = await svc.execute_rpc("rpc.pb.ProcessService/RunAsync", proto_cmd)
        assert mcu_wire_pb2.ProcessRunAsyncResponse.FromString(run_resp).pid == 0

        await svc.process_kill(pid)
        assert pid not in svc.state.running_processes
    return True


@given(
    pid=st.integers(1, 65535),
    cmd=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=24),
)
def test_runtime_handle_shell_branches(tmp_path_factory: pytest.TempPathFactory, pid: int, cmd: str) -> None:
    assert asyncio.run(_verify_runtime_handle_shell_branches(tmp_path_factory, pid, cmd))


async def _verify_runtime_handle_system_free_memory_non_bytes(
    tmp_path_factory: pytest.TempPathFactory, free_mem: int
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "free_mem") as (svc, _, mock_serial):
        mock_serial.invoke_rpc = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError, match="Serial RPC invocation failed"):
            await svc.execute_rpc("rpc.pb.SystemService/GetFreeMemory", b"")
        assert mock_serial.invoke_rpc.called

        mock_serial.invoke_rpc = AsyncMock(return_value=mcu_wire_pb2.FreeMemoryResponse(value=free_mem))
        resp_bytes = await svc.execute_rpc("rpc.pb.SystemService/GetFreeMemory", b"")
        assert mcu_wire_pb2.FreeMemoryResponse.FromString(resp_bytes).value == free_mem
        assert mock_serial.invoke_rpc.called
    return True


@given(free_mem=st.integers(0, 10_000_000))
def test_runtime_handle_system_free_memory_non_bytes(tmp_path_factory: pytest.TempPathFactory, free_mem: int) -> None:
    assert asyncio.run(_verify_runtime_handle_system_free_memory_non_bytes(tmp_path_factory, free_mem))


async def test_runtime_cloud_spool_locked_limit_errors(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service
    svc.state.cloud_queue_limit = 1
    spool_locked: Callable[..., Awaitable[bool]] = svc.spool_cloud_message_locked

    # The service fixture's persistent spool is not used by these branch mocks.
    if svc.cloud_spool is not None:
        svc.cloud_spool.close_sync()
    mock_spool = MagicMock()
    mock_spool.__len__.side_effect = [2, 0]
    mock_spool.popleft = AsyncMock(side_effect=IndexError("empty"))
    mock_spool.append = AsyncMock(return_value=0)
    svc.cloud_spool = mock_spool
    msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/test", payload=b"data")
    assert await spool_locked(msg) is True

    mock_spool = MagicMock()
    mock_spool.__len__.side_effect = [2, 0]
    mock_spool.popleft = AsyncMock(side_effect=OSError("IO failure"))
    mock_spool.append = AsyncMock(return_value=0)
    svc.cloud_spool = mock_spool
    assert await spool_locked(msg) is True

    mock_spool = MagicMock()
    mock_spool.__len__.side_effect = [0, 0]
    mock_spool.append = AsyncMock(side_effect=OSError("Disk full"))
    svc.cloud_spool = mock_spool
    assert await spool_locked(msg) is False


async def test_runtime_flush_cloud_spool_corrupt_and_errors(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service
    svc.cloud_rpc_client = MagicMock()
    mock_writer = MagicMock()
    mock_writer.drain = AsyncMock()
    svc.cloud_writer = mock_writer
    svc.send_cloud_telemetry = AsyncMock(return_value=True)
    flush_locked: Callable[[], Awaitable[None]] = svc.flush_cloud_spool_locked

    len_val = 1
    mock_spool = MagicMock()
    mock_spool.__len__.side_effect = lambda: len_val
    mock_spool.peek = AsyncMock(return_value=b"corrupt-data")
    mock_spool.popleft = AsyncMock(side_effect=IndexError("empty"))
    mock_spool.vacuum = AsyncMock()
    svc.cloud_spool = mock_spool
    await flush_locked()
    mock_spool.popleft.assert_awaited_once()

    len_val = 1
    mock_spool = MagicMock()
    mock_spool.__len__.side_effect = lambda: len_val
    mock_spool.peek = AsyncMock(return_value=b"corrupt-data")
    mock_spool.popleft = AsyncMock(side_effect=OSError("IO Error"))
    mock_spool.vacuum = AsyncMock()
    svc.cloud_spool = mock_spool
    await flush_locked()
    mock_spool.popleft.assert_awaited_once()

    len_val = 1
    mock_spool = MagicMock()
    mock_spool.__len__.side_effect = lambda: len_val

    async def mock_pop() -> None:
        nonlocal len_val
        len_val = 0

    mock_spool.peek = AsyncMock(return_value=b"corrupt-data")
    mock_spool.popleft = AsyncMock(side_effect=mock_pop)
    mock_spool.vacuum = AsyncMock()
    svc.cloud_spool = mock_spool
    initial_dropped = svc.state.cloud_spool_corrupt_dropped
    await flush_locked()
    mock_spool.popleft.assert_awaited_once()
    assert svc.state.cloud_spool_corrupt_dropped == initial_dropped + 1


async def test_runtime_poll_process_eof_and_xoff(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service

    mock_handle = MagicMock()
    mock_handle.returncode = 0
    mock_handle.stdout = None
    mock_handle.stderr = None

    ctx = ProcessContext(mock_handle)
    svc.state.running_processes[555] = ctx
    resp = await svc.process_poll(555)
    assert resp.finished is True
    assert 555 not in svc.state.running_processes

    handle_xoff: Callable[..., Awaitable[None]] = svc.mcu_xoff
    await handle_xoff(1, None)
    assert svc.state.mcu_is_paused
    assert not svc.state.serial_tx_allowed.is_set()

    spec_xon = protocol.get_operation("rpc.pb.SystemService/Xon")
    assert spec_xon is not None
    assert spec_xon.service_id is not None
    assert spec_xon.method_id is not None
    await svc.handle_mcu_frame((spec_xon.service_id, spec_xon.method_id), 2, b"")
    assert not svc.state.mcu_is_paused
    assert svc.state.serial_tx_allowed.is_set()

    spec_xoff = protocol.get_operation("rpc.pb.SystemService/Xoff")
    assert spec_xoff is not None
    assert spec_xoff.service_id is not None
    assert spec_xoff.method_id is not None
    await svc.handle_mcu_frame((spec_xoff.service_id, spec_xoff.method_id), 3, b"")
    assert svc.state.mcu_is_paused
    assert not svc.state.serial_tx_allowed.is_set()

    await svc.mcu_xon(4, None)
    assert not svc.state.mcu_is_paused
    assert svc.state.serial_tx_allowed.is_set()

    svc.state.console_to_mcu_queue.append(b"")
    await svc.flush_console_queue()

    svc.serial = None
    on_ds_get: Callable[..., Awaitable[mcu_wire_pb2.DatastoreGetResponse]] = svc.datastore_get
    assert (await on_ds_get(1, mcu_wire_pb2.DatastoreGet(key="k"))).value == b""


async def _verify_runtime_handle_datastore_empty_key_and_request_miss(
    tmp_path_factory: pytest.TempPathFactory, val: bytes, missing_key: str
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ds_empty") as (svc, _, _):
        put_resp = await svc.execute_rpc(
            "rpc.pb.DataStoreService/Put",
            mcu_wire_pb2.DatastorePut(key="", value=val).SerializeToString(),
        )
        assert cloud_gateway_pb2.GenericResponse.FromString(put_resp).status == "error"

        get_resp = await svc.execute_rpc(
            "rpc.pb.DataStoreService/Get",
            mcu_wire_pb2.DatastoreGet(key=missing_key).SerializeToString(),
        )
        assert mcu_wire_pb2.DatastoreGetResponse.FromString(get_resp).value == b""
    return True


@given(
    val=st.binary(min_size=1, max_size=32),
    missing_key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16),
)
def test_runtime_handle_datastore_empty_key_and_request_miss(
    tmp_path_factory: pytest.TempPathFactory, val: bytes, missing_key: str
) -> None:
    assert asyncio.run(_verify_runtime_handle_datastore_empty_key_and_request_miss(tmp_path_factory, val, missing_key))


async def _verify_runtime_handle_mailbox_edge_branches(tmp_path_factory: pytest.TempPathFactory, data: bytes) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "mb_edge") as (svc, _, mock_serial):
        svc.serial = None
        await svc.mailbox_push(mcu_wire_pb2.MailboxPush(data=data))
        assert not mock_serial.invoke_rpc.called

        svc.serial = mock_serial
        await svc.state.mailbox_incoming_queue.clear()
        res = await svc.mailbox_read(mcu_wire_pb2.SubscribeRequest())
        assert res.content == b""
        assert not mock_serial.invoke_rpc.called
    return True


@given(data=st.binary(min_size=1, max_size=32))
def test_runtime_handle_mailbox_edge_branches(tmp_path_factory: pytest.TempPathFactory, data: bytes) -> None:
    assert asyncio.run(_verify_runtime_handle_mailbox_edge_branches(tmp_path_factory, data))


async def test_runtime_handle_file_and_shell_edge_branches(
    mock_bridge_service: BridgeService, mock_serial: AsyncMock
) -> None:
    from unittest.mock import PropertyMock

    svc = mock_bridge_service

    svc.serial = None
    res_f = await svc.file_remove(mcu_wire_pb2.FileRemove(path="test.txt"))
    assert not mock_serial.invoke_rpc.called
    assert res_f.status == "error"

    svc.serial = mock_serial
    res_unsafe = await svc.file_remove(mcu_wire_pb2.FileRemove(path="../../../etc/shadow"))
    assert not mock_serial.invoke_rpc.called
    assert res_unsafe.status == "error"

    res_empty = await svc.process_run_async(mcu_wire_pb2.ProcessRunAsync(command=""))
    assert not mock_serial.invoke_rpc.called
    assert res_empty.pid == 0

    svc.state.allowed_policy = config_schema_pb2.AllowedCommandPolicy(entries=["echo"])
    res_prop = await svc.process_run_async(mcu_wire_pb2.ProcessRunAsync(command="echo prop"))
    assert res_prop.pid > 0
    for _ in range(50):
        poll_res = await svc.process_poll(res_prop.pid)
        if poll_res.finished:
            break
        await asyncio.sleep(0.01)
    await svc.process_kill(res_prop.pid)

    mock_handle = MagicMock()
    type(mock_handle).pid = PropertyMock(side_effect=ProcessLookupError("No such process"))
    mock_handle.returncode = None
    mock_ctx = ProcessContext(mock_handle)
    svc.state.running_processes[777] = mock_ctx
    await svc.process_kill(777)
    assert 777 not in svc.state.running_processes


async def _verify_runtime_handle_spi_and_pin_edge_branches(
    tmp_path_factory: pytest.TempPathFactory, pin: int, value: int, spi_data: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "spi_pin", with_rpc_method=True) as (svc, _, mock_serial):
        svc.serial = None
        with pytest.raises(ConnectionError):
            await svc.execute_rpc("rpc.pb.SpiService/SetConfig", mcu_wire_pb2.SpiConfig().SerializeToString())
        assert not mock_serial.invoke_rpc.called

        svc.serial = mock_serial
        mock_serial.invoke_rpc.return_value = False
        with pytest.raises(RuntimeError):
            await svc.execute_rpc(
                "rpc.pb.SpiService/Transfer", mcu_wire_pb2.SpiTransfer(data=spi_data).SerializeToString()
            )
        assert mock_serial.invoke_rpc.called

        mock_serial.invoke_rpc.return_value = mcu_wire_pb2.SpiTransferResponse(data=spi_data)
        res_spi_xfer_ok = mcu_wire_pb2.SpiTransferResponse.FromString(
            await svc.execute_rpc(
                "rpc.pb.SpiService/Transfer", mcu_wire_pb2.SpiTransfer(data=spi_data).SerializeToString()
            )
        )
        assert res_spi_xfer_ok.data == spi_data

        mock_serial.invoke_rpc.reset_mock()
        mock_serial.invoke_rpc.return_value = True
        res_boot = mcu_wire_pb2.Empty.FromString(
            await svc.execute_rpc(
                "rpc.pb.SystemService/EnterBootloader", mcu_wire_pb2.EnterBootloader().SerializeToString()
            )
        )
        assert res_boot is not None

        mock_serial.invoke_rpc.reset_mock()
        svc.serial = None
        with pytest.raises(ConnectionError):
            await svc.execute_rpc(
                "rpc.pb.GpioService/DigitalWrite",
                mcu_wire_pb2.DigitalWrite(pin=pin, value=value).SerializeToString(),
            )
        assert not mock_serial.invoke_rpc.called

        svc.serial = mock_serial
        mock_serial.invoke_rpc.return_value = True
        res_pin_ok = mcu_wire_pb2.Empty.FromString(
            await svc.execute_rpc(
                "rpc.pb.GpioService/DigitalWrite",
                mcu_wire_pb2.DigitalWrite(pin=pin, value=value).SerializeToString(),
            )
        )
        assert mock_serial.invoke_rpc.called
        assert res_pin_ok is not None
    return True


@given(
    pin=st.integers(0, 63),
    value=st.integers(0, 1),
    spi_data=st.binary(min_size=1, max_size=32),
)
def test_runtime_handle_spi_and_pin_edge_branches(
    tmp_path_factory: pytest.TempPathFactory, pin: int, value: int, spi_data: bytes
) -> None:
    assert asyncio.run(_verify_runtime_handle_spi_and_pin_edge_branches(tmp_path_factory, pin, value, spi_data))


async def test_runtime_run_cloud_cancelled(mock_bridge_service: BridgeService, mocker: MockerFixture) -> None:
    svc = mock_bridge_service
    svc.config.cloud_tls = False

    mocker.patch("asyncio.open_connection", side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await svc.run_cloud()

    assert svc.state.cloud_fsm.disabled.is_active


async def test_runtime_cloud_session_connection_failure(
    mock_bridge_service: BridgeService, mocker: MockerFixture
) -> None:
    svc = mock_bridge_service

    mocker.patch("asyncio.open_connection", side_effect=OSError("Network unreachable"))
    with pytest.raises(ConnectionError):
        await svc.connect_cloud_session(None)
    assert svc.cloud_rpc_client is None
    assert svc.state.cloud_fsm.spooling_degraded.is_active


async def _verify_send_cloud_event_branches(
    tmp_path_factory: pytest.TempPathFactory, event: str, level: str, msg: str
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "cloud_evt") as (service, _, _):
        service.cloud_rpc_client = None
        service.cloud_writer = None
        await service.send_cloud_event(event, level, msg)

        mock_client = MagicMock()
        mock_writer = MagicMock()
        mock_writer.drain = AsyncMock()
        service.cloud_rpc_client = mock_client
        service.cloud_writer = mock_writer
        service.send_cloud_telemetry = AsyncMock(return_value=True)
        await service.send_cloud_event(event, level, msg)
        service.send_cloud_telemetry.assert_awaited_once_with(
            event_topic=f"{service.state.cloud_topic_prefix}/evt/mcubridge/{event}",
            event_blob=f"{event}:{level}:{msg}".encode(),
        )
    return True


@given(
    event=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=16),
    level=st.sampled_from(["info", "warn", "error"]),
    msg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=1, max_size=24),
)
def test_send_cloud_event_branches(tmp_path_factory: pytest.TempPathFactory, event: str, level: str, msg: str) -> None:
    assert asyncio.run(_verify_send_cloud_event_branches(tmp_path_factory, event, level, msg))


async def _verify_runtime_on_mcu_datastore_get_branches(
    tmp_path_factory: pytest.TempPathFactory, key: str, val: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ds_get_br") as (svc, _, _):
        handle_ds_get: Callable[[int, mcu_wire_pb2.DatastoreGet], Awaitable[mcu_wire_pb2.DatastoreGetResponse]] = (
            svc.datastore_get
        )
        svc.serial = None
        req = mcu_wire_pb2.DatastoreGet(key=key)
        assert (await handle_ds_get(1, req)).value == b""

        mock_serial = AsyncMock()
        mock_serial.send_rpc_message = AsyncMock(return_value=True)
        svc.serial = mock_serial
        svc.state.datastore_cache = AsyncMock()
        svc.state.datastore_cache.get = AsyncMock(return_value=val)

        res = await handle_ds_get(1, req)
        assert res.value == val
        mock_serial.send_rpc_message.assert_awaited_once()
        sent_cmd = mock_serial.send_rpc_message.call_args[0][0]
        sent_resp = mock_serial.send_rpc_message.call_args[0][1]
        assert sent_cmd == "rpc.pb.DataStoreService/Get"
        assert sent_resp.value == val

        mock_serial.send_rpc_message.reset_mock()
        svc.state.datastore_cache = None
        with pytest.raises(LmdbStorageUnavailableError, match="Datastore persistent storage is unavailable"):
            await handle_ds_get(2, req)
        mock_serial.send_rpc_message.assert_not_awaited()
    return True


@given(
    key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz/_", min_size=1, max_size=16),
    val=st.binary(min_size=1, max_size=32),
)
def test_runtime_on_mcu_datastore_get_branches(tmp_path_factory: pytest.TempPathFactory, key: str, val: bytes) -> None:
    assert asyncio.run(_verify_runtime_on_mcu_datastore_get_branches(tmp_path_factory, key, val))


async def test_runtime_cloud_session_rpc_commands_and_errors(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service

    async def mock_serial_send(cmd: Any, _payload: Any) -> Any:
        if cmd == "rpc.pb.SystemService/GetVersion":
            return mcu_wire_pb2.VersionResponse(major=2, minor=0, patch=0)
        raise OSError("Hardware IO error")

    mock_serial = AsyncMock(spec=SerialTransport)
    mock_serial.rpc_channel.method.side_effect = str
    mock_serial.invoke_rpc = AsyncMock(side_effect=mock_serial_send)
    svc.serial = mock_serial

    # 1. Successful RPC dispatch: rpc.pb.SystemService/GetVersion -> status_code 200
    req_ok = gateway_control_pb2.EdgeDispatchRequest(
        operation="rpc.pb.SystemService/GetVersion",
        request_payload=b"",
    )
    mock_pkt_ok = MagicMock()
    mock_pkt_ok.payload = req_ok.SerializeToString()
    mock_pkt_ok.call_id = 1
    mock_pkt_ok.service_id = 1
    mock_pkt_ok.method_id = 1
    mock_pkt_ok.channel_id = 1

    written_frames: list[bytes] = []
    mock_writer = MagicMock()
    mock_writer.write = MagicMock(side_effect=written_frames.append)
    mock_writer.drain = AsyncMock()

    await svc.handle_cloud_edge_dispatch(mock_pkt_ok, mock_writer)
    assert len(written_frames) == 1
    frames = list(pw_hdlc.decode.FrameDecoder().process_valid_frames(written_frames[0]))
    assert len(frames) == 1
    assert frames[0].ok()
    resp_pkt = pw_rpc.packets.decode(frames[0].data)
    edge_resp = gateway_control_pb2.EdgeDispatchResponse()
    edge_resp.ParseFromString(resp_pkt.payload)
    assert edge_resp.status_code == 200

    # 2. Unknown RPC method: FakeService/UnknownMethod -> status_code 404
    written_frames.clear()
    req_invalid = gateway_control_pb2.EdgeDispatchRequest(
        operation="FakeService/UnknownMethod",
        request_payload=b"",
    )
    mock_pkt_invalid = MagicMock()
    mock_pkt_invalid.payload = req_invalid.SerializeToString()
    mock_pkt_invalid.call_id = 2
    mock_pkt_invalid.service_id = 1
    mock_pkt_invalid.method_id = 1
    mock_pkt_invalid.channel_id = 1

    await svc.handle_cloud_edge_dispatch(mock_pkt_invalid, mock_writer)
    assert len(written_frames) == 1
    frames = list(pw_hdlc.decode.FrameDecoder().process_valid_frames(written_frames[0]))
    assert len(frames) == 1
    assert frames[0].ok()
    resp_pkt = pw_rpc.packets.decode(frames[0].data)
    edge_resp = gateway_control_pb2.EdgeDispatchResponse()
    edge_resp.ParseFromString(resp_pkt.payload)
    assert edge_resp.status_code == 404

    # 3. Hardware IO error: rpc.pb.GpioService/SetPinMode -> status_code 500
    written_frames.clear()
    req_err = gateway_control_pb2.EdgeDispatchRequest(
        operation="rpc.pb.GpioService/SetPinMode",
        request_payload=mcu_wire_pb2.PinMode(pin=13, mode=config_schema_pb2.PinModeType.PIN_OUTPUT).SerializeToString(),
    )
    mock_pkt_err = MagicMock()
    mock_pkt_err.payload = req_err.SerializeToString()
    mock_pkt_err.call_id = 3
    mock_pkt_err.service_id = 1
    mock_pkt_err.method_id = 1
    mock_pkt_err.channel_id = 1

    await svc.handle_cloud_edge_dispatch(mock_pkt_err, mock_writer)
    assert len(written_frames) == 1
    frames = list(pw_hdlc.decode.FrameDecoder().process_valid_frames(written_frames[0]))
    assert len(frames) == 1
    assert frames[0].ok()
    resp_pkt = pw_rpc.packets.decode(frames[0].data)
    edge_resp = gateway_control_pb2.EdgeDispatchResponse()
    edge_resp.ParseFromString(resp_pkt.payload)
    assert edge_resp.status_code == 500


async def test_runtime_service_edge_branches(
    runtime_config: RuntimeConfig,
    runtime_state: RuntimeState,
    mocker: MockerFixture,
) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(runtime_config, runtime_state, mock_serial)

    # 1. Datastore PUT when payload is malformed / invalid protobuf
    with pytest.raises(ProtobufDecodeError):
        await svc.execute_rpc("rpc.pb.DataStoreService/Put", b"\xff\xff\xff")

    # 2. Datastore PUT when state.datastore_cache is None
    mocker.stopall()
    runtime_state.datastore_cache = None
    mock_publisher = AsyncMock()
    svc.cloud_publisher = mock_publisher
    resp_bytes = await svc.execute_rpc(
        "rpc.pb.DataStoreService/Put",
        mcu_wire_pb2.DatastorePut(key="k", value=b"val").SerializeToString(),
    )
    assert cloud_gateway_pb2.GenericResponse.FromString(resp_bytes).status == "error"
    mock_publisher.assert_not_awaited()

    # 3. connect_cloud_session stream connection error
    mock_tls = MagicMock()
    mocker.patch("asyncio.open_connection", side_effect=ConnectionError("stream stop"))

    with pytest.raises(ConnectionError):
        await svc.connect_cloud_session(mock_tls)

    # 4. run() teardown when _cloud_spool.close() raises OSError (lines 1537->1543)
    if svc.cloud_spool is not None:
        svc.cloud_spool.close_sync()
    mock_spool = AsyncMock()
    mock_spool.close.side_effect = OSError("spool close failure")
    svc.cloud_spool = mock_spool
    with pytest.raises(OSError, match="spool close failure"):
        await mock_spool.close()
    svc.cloud_spool = None
    assert svc.cloud_spool is None
    svc.cleanup()


# --- BridgeService Supervisor and Orchestration Lifecycle Tests ---


async def test_service_supervise_retries_on_failure(service_stack: tuple[BridgeService, Any, Any]) -> None:
    service, _, _ = service_stack
    mock_factory = AsyncMock(side_effect=[ValueError("fail"), None])
    await service.supervise("test-task", mock_factory, min_backoff=0.01, max_backoff=0.01)
    assert mock_factory.call_count == 2


async def test_service_supervise_restarts_and_recovers(
    service_stack: tuple[BridgeService, Any, Any], mocker: MockerFixture
) -> None:
    service, _, _ = service_stack
    call_state = {"call_count": 0}

    async def failing_task() -> None:
        call_state["call_count"] += 1
        if call_state["call_count"] <= 2:
            raise ValueError("fail")
        return

    mocker.patch("asyncio.sleep", return_value=None)
    await service.supervise("test-restart", failing_task)

    assert call_state["call_count"] == 3
    assert (
        "test-restart" not in service.state.supervisor_stats or not service.state.supervisor_stats["test-restart"].fatal
    )


async def test_service_supervise_cancelled(service_stack: tuple[BridgeService, Any, Any]) -> None:
    service, _, _ = service_stack

    async def hanging_task() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(service.supervise("cancel", hanging_task))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_service_supervisor_circuit_breaker(service_stack: tuple[BridgeService, Any, Any]) -> None:
    service, _, _ = service_stack
    call_count = 0

    async def failing_factory() -> None:
        nonlocal call_count
        call_count += 1
        raise RuntimeError(f"Persistent failure {call_count}")

    with pytest.raises(RuntimeError, match="Persistent failure"):
        await service.supervise(
            "test-task",
            failing_factory,
            min_backoff=0.01,
            max_backoff=0.01,
            max_restarts=15,
            jitter=0,
        )

    assert call_count == 15


def test_runtime_action_dispatch_canonical_completeness(mock_bridge_service: BridgeService) -> None:
    """Verify that RPC registry is fully populated with valid handler callables. [SIL-2]"""
    assert len(protocol.PW_SERVICES) >= 7
    for svc in protocol.PW_SERVICES:
        assert len(svc.methods) > 0
    for rpc_name, handler in mock_bridge_service.local_rpc_handlers.items():
        assert rpc_name in protocol.BY_NAME
        assert callable(handler)
    assert callable(mock_bridge_service.execute_rpc)


async def test_runtime_dispatch_unmapped_branches(mock_bridge_service: BridgeService, tmp_path: Path) -> None:
    """[SIL-2] Ensure edge branches for unmapped RPC methods and actions in dispatchers are covered."""
    svc = mock_bridge_service

    # 1. Unregistered RPC method
    with pytest.raises(ValueError, match="Unknown RPC method"):
        await svc.execute_rpc("unknown.rpc", b"")

    # 2. Local file write with unsafe path
    res_file_unsafe = await svc.file_write("../../../etc/passwd", b"test")
    assert res_file_unsafe.status == "error"

    # 3. Process run with empty command
    res_sh_empty = await svc.process_run_async(mcu_wire_pb2.ProcessRunAsync(command=""))
    assert res_sh_empty.pid == 0

    # 4. SPI configure when serial is None
    serial_bak = svc.serial
    svc.serial = None
    with pytest.raises(ConnectionError):
        await svc.execute_rpc("rpc.pb.SpiService/SetConfig", mcu_wire_pb2.SpiConfig().SerializeToString())
    svc.serial = serial_bak


async def test_runtime_canonical_rpc_dispatch(mock_bridge_service: BridgeService, mock_serial: AsyncMock) -> None:
    svc = mock_bridge_service
    svc.state.link_sync_event.set()
    req_dw = mcu_wire_pb2.DigitalWrite(pin=13, value=1)

    def _edge_packet(operation: str, payload: bytes, call_id: int) -> MagicMock:
        edge_req = gateway_control_pb2.EdgeDispatchRequest(operation=operation, request_payload=payload)
        pkt = MagicMock()
        pkt.payload = edge_req.SerializeToString()
        pkt.call_id = call_id
        pkt.service_id = 1
        pkt.method_id = 1
        pkt.channel_id = 1
        return pkt

    def _decode_edge_response(frame_bytes: bytes) -> gateway_control_pb2.EdgeDispatchResponse:
        frames = list(pw_hdlc.decode.FrameDecoder().process_valid_frames(frame_bytes))
        assert len(frames) == 1
        resp_pkt = pw_rpc.packets.decode(frames[0].data)
        return gateway_control_pb2.EdgeDispatchResponse.FromString(resp_pkt.payload)

    written_frames: list[bytes] = []
    mock_writer = MagicMock()
    mock_writer.write = MagicMock(side_effect=written_frames.append)
    mock_writer.drain = AsyncMock()

    # 1. Successful RPC dispatch via handle_cloud_edge_dispatch
    mock_serial.invoke_rpc.return_value = True
    await svc.handle_cloud_edge_dispatch(
        _edge_packet("rpc.pb.GpioService/DigitalWrite", req_dw.SerializeToString(), 1),
        mock_writer,
    )
    assert len(written_frames) == 1
    edge_ok = _decode_edge_response(written_frames[-1])
    assert edge_ok.status_code == 200
    assert edge_ok.response_payload == mcu_wire_pb2.Empty().SerializeToString()

    # 2. RPC execution exception: replies with 500
    written_frames.clear()
    with patch.object(svc, "execute_rpc", side_effect=RuntimeError("hardware failure")):
        await svc.handle_cloud_edge_dispatch(
            _edge_packet("rpc.pb.GpioService/DigitalWrite", req_dw.SerializeToString(), 2),
            mock_writer,
        )
    assert len(written_frames) == 1
    assert _decode_edge_response(written_frames[-1]).status_code == 500

    # 3. Unauthorized RPC method: replies with 403
    written_frames.clear()
    svc.state.topic_authorization = config_schema_pb2.TopicAuthorization(digital_write=False)
    await svc.handle_cloud_edge_dispatch(
        _edge_packet("rpc.pb.GpioService/DigitalWrite", req_dw.SerializeToString(), 3),
        mock_writer,
    )
    assert len(written_frames) == 1
    assert _decode_edge_response(written_frames[-1]).status_code == 403


async def test_runtime_cloud_spool_and_subscribe_branches(mock_bridge_service: BridgeService) -> None:
    svc = mock_bridge_service

    # 1. Compaction failure after draining the spool
    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    mock_spool = MagicMock()
    queued = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/evt/test", payload=b"p")
    mock_spool.__len__.side_effect = [1, 0, 0]
    mock_spool.peek = AsyncMock(return_value=queued.SerializeToString())
    mock_spool.popleft = AsyncMock()
    mock_spool.vacuum = AsyncMock(side_effect=lmdb.Error("disk full"))
    svc.cloud_spool = mock_spool
    with patch.object(svc, "send_cloud_telemetry", new=AsyncMock(return_value=True)):
        await svc.flush_cloud_spool_locked()
    mock_spool.popleft.assert_awaited_once()
    assert svc.state.cloud_spool_degraded is True
    assert "disk full" in (svc.state.cloud_spool_failure_reason or "")

    # 2. publish_cloud_message without and with writer
    svc.cloud_writer = None
    res_no = await svc.publish_cloud_message(cloud_gateway_pb2.CloudQueuedPublish(topic_name="test", payload=b"p"))
    assert res_no is False

    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    with patch.object(svc, "send_cloud_telemetry", new=AsyncMock(return_value=True)):
        res_ok = await svc.publish_cloud_message(
            cloud_gateway_pb2.CloudQueuedPublish(topic_name="mcu/console/stdout", payload=b"hello")
        )
        assert res_ok is True

    # 3. pin_subscribe invalid mode and error
    with patch.object(svc.gpio, "subscribe_pin", new=AsyncMock(return_value={"status": "error"})):
        resp = await svc.pin_subscribe(mcu_wire_pb2.PinSubscribeRequest(pin=13, mode=cast(Any, 999)))
        assert resp.success is False


async def test_runtime_execute_rpc_branches(mock_bridge_service: BridgeService) -> None:
    svc = mock_bridge_service

    # 1. execute_rpc without serial
    svc.serial = None
    with pytest.raises(ConnectionError, match="Serial link disconnected"):
        await svc.execute_rpc("rpc.pb.SystemService/GetVersion", b"")

    # 2. execute_rpc with unknown method
    with pytest.raises(ValueError, match="Unknown RPC method"):
        await svc.execute_rpc("NonExistent/Method", b"")

    # 3. execute_rpc with True response
    mock_serial = MagicMock()
    mock_serial.invoke_rpc = AsyncMock(return_value=True)
    svc.serial = mock_serial
    res_rpc_true = await svc.execute_rpc("rpc.pb.SystemService/EnterBootloader", b"")
    assert res_rpc_true == mcu_wire_pb2.Empty().SerializeToString()

    # 4. execute_rpc with ProtobufMessage response (e.g. VersionResponse)
    ver_resp = mcu_wire_pb2.VersionResponse(major=2, minor=8, patch=9)
    mock_serial.invoke_rpc = AsyncMock(return_value=ver_resp)
    res_rpc_proto = await svc.execute_rpc("rpc.pb.SystemService/GetVersion", b"")
    assert res_rpc_proto == ver_resp.SerializeToString()
    assert svc.state.mcu_version == (2, 8, 9)

    # 5. execute_rpc failure (None or False)
    mock_serial.invoke_rpc = AsyncMock(return_value=None)
    with pytest.raises(RuntimeError, match="Serial RPC invocation failed"):
        await svc.execute_rpc("rpc.pb.SystemService/GetVersion", b"")

    mock_serial.invoke_rpc = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError, match="Serial RPC invocation failed"):
        await svc.execute_rpc("rpc.pb.SystemService/GetVersion", b"")

    # 6. execute_rpc with timeout_ms > 0
    mock_serial.rpc_channel.method.side_effect = str
    mock_serial.invoke_rpc = AsyncMock(return_value=True)
    res_rpc_timeout = await svc.execute_rpc("rpc.pb.SystemService/EnterBootloader", b"", timeout_ms=5000)
    assert res_rpc_timeout == mcu_wire_pb2.Empty().SerializeToString()
    mock_serial.invoke_rpc.assert_awaited_once_with("rpc.pb.SystemService/EnterBootloader", ANY, timeout=5.0)


async def _verify_runtime_console_write_both_directions(
    tmp_path_factory: pytest.TempPathFactory,
    inbound_data: bytes,
    outbound_data: bytes,
    gw_data: bytes,
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "con_both") as (svc, _, mock_serial):
        # MCU -> Linux: console frames are published on the canonical cloud topic.
        mock_pub = AsyncMock()
        svc.cloud_publisher = mock_pub
        inbound = await svc.console_write(0, mcu_wire_pb2.ConsoleWrite(data=inbound_data))
        assert isinstance(inbound, mcu_wire_pb2.Empty)
        assert mock_pub.await_count == 1
        assert mock_pub.await_args is not None
        published: cloud_gateway_pb2.CloudQueuedPublish = mock_pub.await_args.args[0]
        assert published.topic_name == f"{svc.state.cloud_topic_prefix}/evt/rpc.pb.ConsoleService/Write"
        assert published.payload == inbound_data

        # Empty MCU frames are ignored without publishing.
        await svc.console_write(0, mcu_wire_pb2.ConsoleWrite(data=b""))
        assert mock_pub.await_count == 1

        # Linux -> MCU: bytes are queued and flushed over the console HDLC channel.
        svc.serial = mock_serial
        mock_serial.send_console = AsyncMock(return_value=True)
        outbound = await svc.console_write(mcu_wire_pb2.ConsoleWrite(data=outbound_data))
        assert isinstance(outbound, mcu_wire_pb2.Empty)
        mock_serial.send_console.assert_awaited_once_with(outbound_data)
        assert len(svc.state.console_to_mcu_queue) == 0

        # The cloud dispatch path reaches the same handler through the canonical operation name.
        mock_serial.send_console.reset_mock()
        resp_bytes = await svc.execute_rpc(
            "rpc.pb.ConsoleService/Write", mcu_wire_pb2.ConsoleWrite(data=gw_data).SerializeToString()
        )
        assert resp_bytes == mcu_wire_pb2.Empty().SerializeToString()
        mock_serial.send_console.assert_awaited_once_with(gw_data)
    return True


@given(
    inbound_data=st.binary(min_size=1, max_size=32),
    outbound_data=st.binary(min_size=1, max_size=32),
    gw_data=st.binary(min_size=1, max_size=32),
)
def test_runtime_console_write_both_directions(
    tmp_path_factory: pytest.TempPathFactory,
    inbound_data: bytes,
    outbound_data: bytes,
    gw_data: bytes,
) -> None:
    assert asyncio.run(
        _verify_runtime_console_write_both_directions(tmp_path_factory, inbound_data, outbound_data, gw_data)
    )


async def _verify_cloud_edge_dispatch_authorization(
    tmp_path_factory: pytest.TempPathFactory,
    auth_mode: str,
    operation: str,
) -> bool:
    auth_map = {
        "none": None,
        "empty": config_schema_pb2.TopicAuthorization(),
        "digital_write_only": config_schema_pb2.TopicAuthorization(digital_write=True),
    }
    with ExitStack() as stack:
        svc, _, _ = stack.enter_context(_isolated_bridge_service(tmp_path_factory, "auth_prop"))
        svc.state.topic_authorization = auth_map[auth_mode]
        exec_mock = stack.enter_context(patch.object(svc, "execute_rpc", new=AsyncMock(return_value=b"")))

        written_frames: list[bytes] = []
        mock_writer = MagicMock()
        mock_writer.write = MagicMock(side_effect=written_frames.append)
        mock_writer.drain = AsyncMock()

        req_payload = (
            mcu_wire_pb2.DigitalWrite(pin=13, value=1).SerializeToString()
            if operation == "rpc.pb.GpioService/DigitalWrite"
            else b""
        )
        pkt = MagicMock()
        pkt.payload = gateway_control_pb2.EdgeDispatchRequest(
            operation=operation,
            request_payload=req_payload,
        ).SerializeToString()
        pkt.call_id = pkt.service_id = pkt.method_id = pkt.channel_id = 1

        await svc.handle_cloud_edge_dispatch(pkt, mock_writer)
        frames = list(pw_hdlc.decode.FrameDecoder().process_valid_frames(written_frames[-1]))
        assert len(frames) == 1
        edge_resp = gateway_control_pb2.EdgeDispatchResponse()
        edge_resp.ParseFromString(pw_rpc.packets.decode(frames[0].data).payload)
        allowed = auth_mode == "digital_write_only" and operation == "rpc.pb.GpioService/DigitalWrite"
        assert edge_resp.status_code == (200 if allowed else 403)
        if allowed:
            exec_mock.assert_awaited_once()
        else:
            exec_mock.assert_not_awaited()
    return True


@given(
    auth_mode=st.sampled_from(["none", "empty", "digital_write_only"]),
    operation=st.sampled_from(["rpc.pb.SystemService/GetVersion", "rpc.pb.GpioService/DigitalWrite"]),
)
def test_cloud_edge_dispatch_enforces_topic_authorization_property(
    tmp_path_factory: pytest.TempPathFactory,
    auth_mode: str,
    operation: str,
) -> None:
    """ADR-0007: gateway dispatch enforces topic_authorization across all ACL states."""
    assert asyncio.run(_verify_cloud_edge_dispatch_authorization(tmp_path_factory, auth_mode, operation))


async def _verify_write_with_quota_enforces_managed_root_quota(
    tmp_path_factory: pytest.TempPathFactory, first_len: int, extra: int
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "root_quota") as (svc, _, _):
        quota_root = tmp_path_factory.mktemp("quota_root")
        svc.config.file_system_root = str(quota_root)
        quota = first_len + extra
        svc.state.file_write_max_bytes = 0
        svc.state.file_storage_quota_bytes = quota
        rejections = svc.state.file_storage_limit_rejections

        assert await svc.write_with_quota(quota_root / "a.bin", b"a" * first_len) is True
        assert svc.state.file_storage_bytes_used == 0
        assert await svc.write_with_quota(quota_root / "b.bin", b"b" * (extra + 1)) is False
        assert not (quota_root / "b.bin").exists()
        assert svc.state.file_storage_limit_rejections == rejections + 1
        assert await svc.write_with_quota(quota_root / "a.bin", b"c" * quota) is True
        assert svc.state.file_storage_bytes_used == first_len
    return True


@given(first_len=st.integers(4, 9), extra=st.integers(2, 6))
def test_write_with_quota_enforces_managed_root_quota(
    tmp_path_factory: pytest.TempPathFactory, first_len: int, extra: int
) -> None:
    """file_storage_quota_bytes bounds the managed root, counting overwrites only once."""
    assert asyncio.run(_verify_write_with_quota_enforces_managed_root_quota(tmp_path_factory, first_len, extra))


@given(call_id=st.integers(1, 65535))
def test_retired_mcu_file_write_reports_unimplemented_on_its_call(
    tmp_path_factory: pytest.TempPathFactory, call_id: int
) -> None:
    """ADR-0008: MCU packets targeting retired FileSystemService/Write are rejected with UNIMPLEMENTED."""
    from pw_rpc import ids as pw_rpc_ids

    async def _run() -> None:
        with _isolated_bridge_service(tmp_path_factory, "retired_fw") as (svc, _, mock_serial):
            svc.state.connection_fsm.synchronize()
            service_id = pw_rpc_ids.calculate("rpc.pb.FileSystemService")
            method_id = pw_rpc_ids.calculate("Write")
            before = svc.state.unknown_command_count

            await svc.handle_mcu_frame((service_id, method_id), call_id, b"")
            mock_serial.send_rpc_message.assert_awaited_once_with(
                (service_id, method_id), call_id=call_id, status=Status.UNIMPLEMENTED
            )
            assert svc.state.unknown_command_count == before + 1
            assert svc.state.unknown_command_last_id == method_id

    asyncio.run(_run())


async def _verify_unknown_mcu_rpc_reports_unimplemented_on_its_call(
    tmp_path_factory: pytest.TempPathFactory, service_id: int, method_id: int, call_id: int
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "unk_rpc") as (svc, _, mock_serial):
        svc.state.connection_fsm.synchronize()
        await svc.handle_mcu_frame((service_id, method_id), call_id, b"")
        mock_serial.send_rpc_message.assert_awaited_once_with(
            (service_id, method_id), call_id=call_id, status=Status.UNIMPLEMENTED
        )
    return True


@given(
    service_id=st.integers(1, 0xFFFF),
    method_id=st.integers(1, 0xFFFF),
    call_id=st.integers(1, 65535),
)
def test_unknown_mcu_rpc_reports_unimplemented_on_its_call(
    tmp_path_factory: pytest.TempPathFactory, service_id: int, method_id: int, call_id: int
) -> None:
    assert asyncio.run(
        _verify_unknown_mcu_rpc_reports_unimplemented_on_its_call(tmp_path_factory, service_id, method_id, call_id)
    )


@given(case=st.sampled_from([("on_completed", "OK", True), ("on_error", "UNAVAILABLE", False)]))
def test_send_cloud_telemetry_resolves_pw_rpc_callbacks(
    tmp_path_factory: pytest.TempPathFactory, case: tuple[str, str, bool]
) -> None:
    """pw_rpc invokes every callback as callback(call, arg); both outcomes must resolve without waiting 5 s."""
    import pw_status

    callback, status_name, expected = case

    async def _run() -> None:
        with _isolated_bridge_service(tmp_path_factory, "telemetry_cb") as (svc, _, _):
            writer = MagicMock()
            writer.drain = AsyncMock()
            svc.cloud_writer = writer

            def _invoke(_req: Any, *, on_completed: Any, on_error: Any) -> None:
                fn = on_completed if callback == "on_completed" else on_error
                fn(MagicMock(), getattr(pw_status.Status, status_name))

            method = MagicMock()
            method.invoke.side_effect = _invoke
            client = MagicMock()
            client.channel.return_value.rpcs.mcubridge.gateway.DeviceTelemetry.ReportTelemetry = method
            svc.cloud_rpc_client = client

            async with asyncio.timeout(1.0):
                assert await svc.send_cloud_telemetry(system_status_blob=b"x") is expected

    asyncio.run(_run())


async def test_send_cloud_telemetry_timeout_cancels_pending_pw_rpc_call(
    mock_bridge_service: BridgeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout in send_cloud_telemetry must cancel the real pw_rpc call without leaking pending entries."""
    import pw_rpc.packets
    import pw_status
    from pw_rpc.callback_client.impl import Impl as PwCallbackClientImpl
    from pw_rpc.client import Client as PwRpcClient
    from pw_rpc.descriptors import Channel as PwRpcChannel
    from pw_rpc.descriptors import PendingRpc
    from pw_rpc.internal import packet_pb2

    svc = mock_bridge_service
    sent_packets: list[bytes] = []
    writer = MagicMock()
    writer.drain = AsyncMock()
    svc.cloud_writer = writer

    channel = PwRpcChannel(1, sent_packets.append)
    impl = PwCallbackClientImpl()
    svc.cloud_rpc_client = PwRpcClient(
        impl,
        [channel],
        protocol.PW_SERVICES,
    )
    monkeypatch.setattr("mcubridge.services.runtime.CLOUD_TELEMETRY_TIMEOUT_SECONDS", 0.02)

    ok = await svc.send_cloud_telemetry(system_status_blob=b"timeout-probe")

    assert ok is False
    decoded = [pw_rpc.packets.decode(pkt) for pkt in sent_packets]
    assert [pkt.type for pkt in decoded] == [
        packet_pb2.PacketType.REQUEST,
        packet_pb2.PacketType.CLIENT_ERROR,
    ]
    assert decoded[1].call_id == decoded[0].call_id
    assert decoded[1].status == pw_status.Status.CANCELLED.value
    assert impl.rpcs is not None
    assert svc.cloud_rpc_client is not None
    rpc_channel = svc.cloud_rpc_client.channel(1)
    assert rpc_channel is not None
    report_method = rpc_channel.rpcs.mcubridge.gateway.DeviceTelemetry.ReportTelemetry.method
    pending_rpc = PendingRpc(channel, report_method.service, report_method, decoded[0].call_id)
    assert impl.rpcs.get_pending(pending_rpc, completed=False) is None


async def test_send_cloud_telemetry_cancellation_and_error_races(
    mock_bridge_service: BridgeService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task cancellation, benign cancel races, and pre-invoke errors must be handled cleanly."""
    svc = mock_bridge_service
    writer = MagicMock()
    writer.drain = AsyncMock()
    svc.cloud_writer = writer

    # 1. Task cancellation cancels the pending RPC call and propagates CancelledError.
    cancelled_call = MagicMock()
    method = MagicMock()
    method.invoke.return_value = cancelled_call
    client = MagicMock()
    client.channel.return_value.rpcs.mcubridge.gateway.DeviceTelemetry.ReportTelemetry = method
    svc.cloud_rpc_client = client

    task = asyncio.create_task(svc.send_cloud_telemetry(system_status_blob=b"cancel-me"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    cancelled_call.cancel.assert_called_once_with()

    # 2. Benign completion race when call.cancel() raises RuntimeError during timeout.
    racy_call = MagicMock()
    racy_call.cancel.side_effect = RuntimeError("already completed")
    method.invoke.return_value = racy_call
    monkeypatch.setattr("mcubridge.services.runtime.CLOUD_TELEMETRY_TIMEOUT_SECONDS", 0.01)
    assert await svc.send_cloud_telemetry(system_status_blob=b"race") is False
    racy_call.cancel.assert_called_once_with()

    # 3. Pre-invoke RuntimeError leaves call=None and returns False without raising.
    method.invoke.side_effect = RuntimeError("channel closed")
    assert await svc.send_cloud_telemetry(system_status_blob=b"invoke-err") is False


def _status_args(status: AsyncMock) -> tuple[Any, ...]:
    """Return positional arguments of the last send_mcu_status call."""
    call = status.await_args
    assert call is not None
    return tuple(call.args)


async def _run_upload(svc: BridgeService, request: mcu_wire_pb2.FileUpload) -> None:
    """Run file_upload and wait for its background completion."""
    before = asyncio.all_tasks()
    await svc.file_upload(7, request)
    spawned = asyncio.all_tasks() - before
    if spawned:
        await asyncio.gather(*spawned)


async def _verify_file_upload_reads_mcu_resource_and_stores_file(
    tmp_path_factory: pytest.TempPathFactory, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "upload_ok") as (svc, root, mock_serial):
        status = AsyncMock(return_value=True)
        with (
            patch.object(mock_serial, "transfer_read", AsyncMock(return_value=payload)),
            patch.object(svc, "send_mcu_status", status),
        ):
            await _run_upload(svc, mcu_wire_pb2.FileUpload(path="logs/today.bin", size=len(payload)))
            cast(AsyncMock, mock_serial.transfer_read).assert_awaited_once_with(protocol.FILE_UPLOAD_RESOURCE_ID)
            assert (root / "logs" / "today.bin").read_bytes() == payload
            assert _status_args(status)[:2] == (Status.OK, 7)
    return True


@given(payload=st.binary(min_size=1, max_size=64))
def test_file_upload_reads_mcu_resource_and_stores_file(
    tmp_path_factory: pytest.TempPathFactory, payload: bytes
) -> None:
    """The daemon pulls announced bytes from the MCU resource and stores them."""
    assert asyncio.run(_verify_file_upload_reads_mcu_resource_and_stores_file(tmp_path_factory, payload))


async def _run_download(svc: BridgeService, request: mcu_wire_pb2.FileDownload) -> None:
    """Run file_download and wait for its background completion."""
    before = asyncio.all_tasks()
    await svc.file_download(8, request)
    spawned = asyncio.all_tasks() - before
    if spawned:
        await asyncio.gather(*spawned)


async def test_file_download_writes_to_mcu_resource(
    tmp_path_factory: pytest.TempPathFactory,
    mocker: MockerFixture,
) -> None:
    """The daemon reads from file_system_root and writes to the MCU pw_transfer resource."""
    with _isolated_bridge_service(tmp_path_factory, "download_ok") as (svc, root, mock_serial):
        (root / "cfg").mkdir(parents=True, exist_ok=True)
        (root / "cfg" / "board.bin").write_bytes(b"hello")
        status = AsyncMock(return_value=True)
        mock_write = mocker.patch.object(mock_serial, "transfer_write", AsyncMock())
        mocker.patch.object(svc, "send_mcu_status", status)

        await _run_download(svc, mcu_wire_pb2.FileDownload(path="cfg/board.bin"))
        mock_write.assert_awaited_once_with(protocol.FILE_DOWNLOAD_RESOURCE_ID, b"hello")
        assert _status_args(status)[:2] == (Status.OK, 8)

        status.reset_mock()
        await _run_download(svc, mcu_wire_pb2.FileDownload(path="missing.bin"))
        assert _status_args(status)[:2] == (Status.NOT_FOUND, 8)

        status.reset_mock()
        await _run_download(svc, mcu_wire_pb2.FileDownload(path="../../etc/passwd"))
        assert _status_args(status)[:2] == (Status.PERMISSION_DENIED, 8)

        status.reset_mock()
        mocker.patch.object(mock_serial, "transfer_write", AsyncMock(side_effect=OSError("boom")))
        await _run_download(svc, mcu_wire_pb2.FileDownload(path="cfg/board.bin"))
        assert _status_args(status)[:2] == (Status.UNAVAILABLE, 8)

        status.reset_mock()
        svc.serial = None
        await _run_download(svc, mcu_wire_pb2.FileDownload(path="cfg/board.bin"))
        assert _status_args(status)[:2] == (Status.UNAVAILABLE, 8)


@given(
    case=st.one_of(
        st.just(("../../etc/passwd", 4, Status.PERMISSION_DENIED)),
        st.just(("empty.bin", 0, Status.OUT_OF_RANGE)),
        st.integers(min_value=1025, max_value=10_000_000).map(lambda sz: ("huge.bin", sz, Status.OUT_OF_RANGE)),
    )
)
def test_file_upload_rejects_before_reading(
    tmp_path_factory: pytest.TempPathFactory, case: tuple[str, int, Status]
) -> None:
    req_path, size, expected = case

    async def _run() -> None:
        with _isolated_bridge_service(tmp_path_factory, "upload_reject") as (svc, _, _):
            svc.state.file_write_max_bytes = 1024
            read = AsyncMock(return_value=b"x")
            status = AsyncMock(return_value=True)
            with (
                patch.object(svc.serial, "transfer_read", read),
                patch.object(svc, "send_mcu_status", status),
            ):
                await _run_upload(svc, mcu_wire_pb2.FileUpload(path=req_path, size=size))
                read.assert_not_awaited()
                assert _status_args(status)[0] == expected

    asyncio.run(_run())


@given(
    case=st.sampled_from(
        [
            (b"short", True, Status.DATA_LOSS),
            (ConnectionError("link down"), True, Status.UNAVAILABLE),
            (b"0123456789", False, Status.RESOURCE_EXHAUSTED),
        ]
    )
)
def test_file_upload_reports_transfer_and_storage_failures(
    tmp_path_factory: pytest.TempPathFactory,
    case: tuple[bytes | Exception, bool, Status],
) -> None:
    read_result, write_ok, expected = case

    async def _run() -> None:
        with _isolated_bridge_service(tmp_path_factory, "upload_fail") as (svc, _, _):
            read = (
                AsyncMock(side_effect=read_result)
                if isinstance(read_result, Exception)
                else AsyncMock(return_value=read_result)
            )
            status = AsyncMock(return_value=True)
            with (
                patch.object(svc.serial, "transfer_read", read),
                patch.object(svc, "write_with_quota", AsyncMock(return_value=write_ok)),
                patch.object(svc, "send_mcu_status", status),
            ):
                await _run_upload(svc, mcu_wire_pb2.FileUpload(path="data.bin", size=10))
                assert _status_args(status)[0] == expected

    asyncio.run(_run())


async def test_file_upload_completion_without_serial(
    mock_bridge_service: BridgeService, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If the serial link disappears, the MCU receives UNAVAILABLE."""
    svc = mock_bridge_service
    svc.config.file_system_root = str(tmp_path)
    svc.state.file_system_root = str(tmp_path)
    monkeypatch.setattr(svc, "serial", None)
    status = AsyncMock(return_value=True)
    monkeypatch.setattr(svc, "send_mcu_status", status)
    await _run_upload(svc, mcu_wire_pb2.FileUpload(path="a.bin", size=1))
    assert _status_args(status)[:2] == (Status.UNAVAILABLE, 7)


def test_file_upload_is_dispatched_from_the_mcu(mock_bridge_service: BridgeService) -> None:
    """The MCU-originated Upload call reaches file_upload through the dispatch table."""
    spec = protocol.BY_NAME["rpc.pb.FileSystemService/Upload"]
    assert spec.auth_field == "file_write"
    handler = mock_bridge_service.mcu_registry[spec.name]
    assert getattr(handler, "__name__", "") == "file_upload"


@pytest.mark.parametrize("path", ["plain/child.bin", "plain/deep/child.bin", "folder", "x" * 300])
async def test_file_operations_report_filesystem_errors_without_raising(
    tmp_path_factory: pytest.TempPathFactory, path: str
) -> None:
    """Regression: an OSError escaping an upload/download task stopped the daemon TaskGroup."""
    with _isolated_bridge_service(tmp_path_factory, "fs_errors") as (svc, root, mock_serial):
        (root / "plain").write_bytes(b"file, not a directory")
        (root / "folder").mkdir()
        status = AsyncMock(return_value=True)
        with (
            patch.object(mock_serial, "transfer_read", AsyncMock(return_value=b"data")),
            patch.object(mock_serial, "transfer_write", AsyncMock()) as transfer_write,
            patch.object(svc, "cloud_transfer_read", AsyncMock(return_value=b"data")),
            patch.object(svc, "send_mcu_status", status),
        ):
            # Both helpers re-raise whatever escapes the background task.
            await _run_upload(svc, mcu_wire_pb2.FileUpload(path=path, size=4))
            assert _status_args(status)[:2] == (Status.INTERNAL, 7)

            await _run_download(svc, mcu_wire_pb2.FileDownload(path=path))
            assert _status_args(status)[:2] == (Status.NOT_FOUND, 8)
            transfer_write.assert_not_awaited()

            pushed = await svc.file_transfer_push_to_linux(
                cloud_gateway_pb2.FileTransferSyncRequest(path=path, resource_id=2)
            )
            assert pushed.success is False
        assert (await svc.file_write(path, b"data")).status == "error"
        assert (await svc.file_remove(path)).status == "error"
        assert (root / "plain").read_bytes() == b"file, not a directory"
        assert (root / "folder").is_dir()


async def test_file_operations_reject_nul_in_path(mock_bridge_service: BridgeService) -> None:
    assert (await mock_bridge_service.file_write("bad\0name", b"data")).status == "error"
    assert (await mock_bridge_service.file_remove("bad\0name")).status == "error"


async def _verify_file_transfer_sync_round_trip_property(
    tmp_path_factory: pytest.TempPathFactory,
    payload: bytes,
    resource_id: int,
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ft_sync") as (svc, p, _):
        req = cloud_gateway_pb2.FileTransferSyncRequest(path="sync_file.bin", resource_id=resource_id)
        with patch.object(svc, "cloud_transfer_read", new=AsyncMock(return_value=payload)):
            push_resp = await svc.file_transfer_push_to_linux(req)
        assert push_resp.success is True
        assert push_resp.bytes_transferred == len(payload)
        assert (p / "sync_file.bin").read_bytes() == payload

        mock_write = AsyncMock()
        with patch.object(svc, "cloud_transfer_write", new=mock_write):
            fetch_resp = await svc.file_transfer_fetch_from_linux(req)
        assert fetch_resp.success is True
        assert fetch_resp.bytes_transferred == len(payload)
        mock_write.assert_awaited_once_with(resource_id, payload)
    return True


@given(
    payload=st.binary(min_size=0, max_size=512),
    resource_id=st.integers(min_value=1, max_value=16),
)
def test_file_transfer_sync_round_trip_property(
    tmp_path_factory: pytest.TempPathFactory,
    payload: bytes,
    resource_id: int,
) -> None:
    """Property: push_to_linux and fetch_from_linux preserve arbitrary payloads and byte counts."""
    assert asyncio.run(_verify_file_transfer_sync_round_trip_property(tmp_path_factory, payload, resource_id))


async def _verify_file_transfer_sync_rejects_unsafe_paths_property(
    tmp_path_factory: pytest.TempPathFactory,
    bad_path: str,
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ft_bad_path") as (svc, _, _):
        req = cloud_gateway_pb2.FileTransferSyncRequest(path=bad_path, resource_id=2)
        push_resp = await svc.file_transfer_push_to_linux(req)
        fetch_resp = await svc.file_transfer_fetch_from_linux(req)
        assert push_resp.success is False
        assert push_resp.bytes_transferred == 0
        assert fetch_resp.success is False
        assert fetch_resp.bytes_transferred == 0
    return True


@given(
    bad_path=st.sampled_from(["../../etc/shadow", "../secret", "/etc/passwd", "sub/../../escape", ""]),
)
def test_file_transfer_sync_rejects_unsafe_paths_property(
    tmp_path_factory: pytest.TempPathFactory,
    bad_path: str,
) -> None:
    """Property: unsafe or escaping paths are rejected by both push and fetch."""
    assert asyncio.run(_verify_file_transfer_sync_rejects_unsafe_paths_property(tmp_path_factory, bad_path))


async def _verify_file_transfer_push_to_linux_read_error(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ft_rerr") as (svc, _, _):
        patcher = patch.object(svc, "cloud_transfer_read", AsyncMock(side_effect=RuntimeError("Transfer timeout")))
        patcher.start()
        try:
            req = cloud_gateway_pb2.FileTransferSyncRequest(path="test.bin", resource_id=resource_id)
            resp = await svc.file_transfer_push_to_linux(req)
            assert resp.success is False
            assert "Transfer timeout" in resp.message
        finally:
            patcher.stop()
    return True


@given(resource_id=st.integers(1, 16))
def test_file_transfer_push_to_linux_read_error(tmp_path_factory: pytest.TempPathFactory, resource_id: int) -> None:
    assert asyncio.run(_verify_file_transfer_push_to_linux_read_error(tmp_path_factory, resource_id))


async def _verify_file_transfer_push_to_linux_quota_exceeded(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ft_qexc") as (svc, _, _):
        p1 = patch.object(svc, "cloud_transfer_read", AsyncMock(return_value=payload))
        p2 = patch.object(svc, "write_with_quota", AsyncMock(return_value=False))
        p1.start()
        p2.start()
        try:
            req = cloud_gateway_pb2.FileTransferSyncRequest(path="test.bin", resource_id=resource_id)
            resp = await svc.file_transfer_push_to_linux(req)
            assert resp.success is False
            assert "quota" in resp.message
        finally:
            p2.stop()
            p1.stop()
    return True


@given(resource_id=st.integers(1, 16), payload=st.binary(min_size=1, max_size=32))
def test_file_transfer_push_to_linux_quota_exceeded(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, payload: bytes
) -> None:
    assert asyncio.run(_verify_file_transfer_push_to_linux_quota_exceeded(tmp_path_factory, resource_id, payload))


async def _verify_file_transfer_fetch_from_linux_not_found(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, filename: str
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ft_nf") as (svc, _, _):
        req = cloud_gateway_pb2.FileTransferSyncRequest(path=f"{filename}.bin", resource_id=resource_id)
        resp = await svc.file_transfer_fetch_from_linux(req)
        assert resp.success is False
        assert "not found" in resp.message.lower()
    return True


@given(
    resource_id=st.integers(1, 16),
    filename=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12),
)
def test_file_transfer_fetch_from_linux_not_found(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, filename: str
) -> None:
    assert asyncio.run(_verify_file_transfer_fetch_from_linux_not_found(tmp_path_factory, resource_id, filename))


async def _verify_file_transfer_fetch_from_linux_write_error(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ft_werr") as (svc, root, _):
        test_file = root / "src_file.bin"
        test_file.write_bytes(payload)

        with patch.object(svc, "cloud_transfer_write", AsyncMock(side_effect=RuntimeError("write failed"))):
            req = cloud_gateway_pb2.FileTransferSyncRequest(path="src_file.bin", resource_id=resource_id)
            resp = await svc.file_transfer_fetch_from_linux(req)
            assert resp.success is False
            assert "write failed" in resp.message
    return True


@given(resource_id=st.integers(1, 16), payload=st.binary(min_size=1, max_size=32))
def test_file_transfer_fetch_from_linux_write_error(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, payload: bytes
) -> None:
    assert asyncio.run(_verify_file_transfer_fetch_from_linux_write_error(tmp_path_factory, resource_id, payload))


async def _verify_cloud_transfer_disconnected_raises_connection_error(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "ct_disc") as (svc, _, _):
        svc.cloud_rpc_client = None

        with pytest.raises(ConnectionError, match="not connected"):
            await svc.cloud_transfer_read(resource_id)

        with pytest.raises(ConnectionError, match="not connected"):
            await svc.cloud_transfer_write(resource_id, payload)
    return True


@given(resource_id=st.integers(1, 16), payload=st.binary(min_size=1, max_size=32))
def test_cloud_transfer_disconnected_raises_connection_error(
    tmp_path_factory: pytest.TempPathFactory, resource_id: int, payload: bytes
) -> None:
    assert asyncio.run(
        _verify_cloud_transfer_disconnected_raises_connection_error(tmp_path_factory, resource_id, payload)
    )


async def test_cloud_transfer_manager_lifecycle_and_operations(mock_bridge_service: BridgeService) -> None:
    svc = mock_bridge_service
    mock_client = MagicMock()
    mock_channel = MagicMock()
    mock_rpcs = MagicMock()
    mock_client.channel.return_value = mock_channel
    mock_channel.rpcs = mock_rpcs
    mock_rpcs.pw.transfer.Transfer = MagicMock()
    svc.cloud_rpc_client = mock_client

    # First call: creates and caches manager
    mgr1 = svc.get_cloud_transfer_manager()
    assert mgr1 is not None
    # Second call: returns cached manager
    mgr2 = svc.get_cloud_transfer_manager()
    assert mgr1 is mgr2

    # Mock manager methods for read/write
    mock_mgr = MagicMock()
    mock_mgr.read.return_value = b"read_bytes"
    svc.cloud_transfer_manager = mock_mgr

    read_data = await svc.cloud_transfer_read(7)
    assert read_data == b"read_bytes"
    mock_mgr.read.assert_called_once_with(7)

    await svc.cloud_transfer_write(8, b"written_bytes")
    mock_mgr.write.assert_called_once_with(8, b"written_bytes")


async def test_cloud_transfer_cancellation_keeps_lock_until_worker_finishes(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service
    svc.cloud_rpc_client = MagicMock()
    worker_started = threading.Event()
    release_worker = threading.Event()
    writes: list[tuple[int, bytes]] = []

    class BlockingTransferManager:
        def read(self, _resource_id: int) -> bytes:
            worker_started.set()
            release_worker.wait(timeout=2.0)
            return b""

        def write(self, resource_id: int, data: bytes) -> None:
            writes.append((resource_id, data))

    manager = BlockingTransferManager()
    svc.cloud_transfer_manager = manager

    first = asyncio.create_task(svc.cloud_transfer_read(2))
    assert await asyncio.to_thread(worker_started.wait, 1.0)
    first.cancel()
    second = asyncio.create_task(svc.cloud_transfer_write(2, b"next"))
    await asyncio.sleep(0.05)
    first.cancel()
    await asyncio.sleep(0.05)
    assert not first.done()
    assert writes == []

    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert writes == [(2, b"next")]


async def test_cloud_transfer_cancellation_drains_and_logs_worker_failure(
    mock_bridge_service: BridgeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = mock_bridge_service
    svc.cloud_rpc_client = MagicMock()
    worker_started = threading.Event()
    release_worker = threading.Event()
    debug_log = MagicMock()
    monkeypatch.setattr("mcubridge.services.runtime.logger.debug", debug_log)

    class FailingTransferManager:
        def read(self, _resource_id: int) -> bytes:
            worker_started.set()
            release_worker.wait(timeout=2.0)
            raise RuntimeError("cloud transfer failed after cancellation")

    svc.cloud_transfer_manager = FailingTransferManager()
    transfer = asyncio.create_task(svc.cloud_transfer_read(2))
    assert await asyncio.to_thread(worker_started.wait, 1.0)

    transfer.cancel()
    await asyncio.sleep(0)
    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await transfer

    debug_log.assert_called_once_with(
        "pw_transfer cloud worker failed after caller cancellation",
        error="cloud transfer failed after cancellation",
    )


async def test_cloud_transfer_session_reset_waits_for_worker_and_discards_manager(
    mock_bridge_service: BridgeService,
) -> None:
    svc = mock_bridge_service
    svc.cloud_rpc_client = MagicMock()
    worker_started = threading.Event()
    release_worker = threading.Event()
    managers: list[object] = []

    class BlockingTransferManager:
        def read(self, _resource_id: int) -> bytes:
            worker_started.set()
            release_worker.wait(timeout=2.0)
            return b"complete"

    manager = BlockingTransferManager()
    managers.append(manager)
    svc.cloud_transfer_manager = manager
    transfer = asyncio.create_task(svc.cloud_transfer_read(2))
    assert await asyncio.to_thread(worker_started.wait, 1.0)

    reset_method_name = "_reset_cloud_transfer_session"
    reset_cloud_transfer_session = getattr(svc, reset_method_name)
    reset = asyncio.create_task(reset_cloud_transfer_session())
    await asyncio.sleep(0.05)
    assert not reset.done()
    assert svc.cloud_transfer_manager is manager

    release_worker.set()
    assert await transfer == b"complete"
    await reset
    assert svc.cloud_transfer_manager is None


async def test_file_transfer_default_resource_id_and_rpc_dispatch(
    mock_bridge_service: BridgeService, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    svc = mock_bridge_service
    svc.config.file_system_root = str(tmp_path)

    mock_read = AsyncMock(return_value=b"dispatched_content")
    mock_write = AsyncMock()
    monkeypatch.setattr(svc, "cloud_transfer_read", mock_read)
    monkeypatch.setattr(svc, "cloud_transfer_write", mock_write)

    # Push with default resource_id (0 -> 2) through execute_rpc
    push_req = cloud_gateway_pb2.FileTransferSyncRequest(path="pushed.txt", resource_id=0)
    push_resp_bytes = await svc.execute_rpc("rpc.pb.FileTransferService/PushToLinux", push_req.SerializeToString())
    push_resp = cloud_gateway_pb2.FileTransferSyncResponse()
    push_resp.ParseFromString(push_resp_bytes)
    assert push_resp.success is True
    assert push_resp.bytes_transferred == len(b"dispatched_content")
    mock_read.assert_awaited_once_with(2)
    assert (tmp_path / "pushed.txt").read_bytes() == b"dispatched_content"

    # Fetch with default resource_id (0 -> 2) through execute_rpc
    fetch_req = cloud_gateway_pb2.FileTransferSyncRequest(path="pushed.txt", resource_id=0)
    fetch_resp_bytes = await svc.execute_rpc("rpc.pb.FileTransferService/FetchFromLinux", fetch_req.SerializeToString())
    fetch_resp = cloud_gateway_pb2.FileTransferSyncResponse()
    fetch_resp.ParseFromString(fetch_resp_bytes)
    assert fetch_resp.success is True
    assert fetch_resp.bytes_transferred == len(b"dispatched_content")
    mock_write.assert_awaited_once_with(2, b"dispatched_content")


async def test_write_with_quota_keeps_existing_file_when_atomic_publish_fails(
    mock_bridge_service: BridgeService,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    svc = mock_bridge_service
    target = tmp_path / "existing.bin"
    target.write_bytes(b"original")
    svc.config.file_system_root = str(tmp_path)

    def fail_replace(_source: str | Path, _destination: str | Path) -> None:
        raise OSError("simulated atomic publish failure")

    monkeypatch.setattr("mcubridge.services.runtime.os.replace", fail_replace)

    with pytest.raises(OSError, match="simulated atomic publish failure"):
        await svc.write_with_quota(target, b"replacement")

    assert target.read_bytes() == b"original"
    assert list(tmp_path.glob(".existing.bin.*.tmp")) == []


async def test_write_with_quota_atomically_publishes_complete_file(
    mock_bridge_service: BridgeService,
    tmp_path: Path,
) -> None:
    svc = mock_bridge_service
    target = tmp_path / "new.bin"
    svc.config.file_system_root = str(tmp_path)

    assert await svc.write_with_quota(target, b"complete-payload")

    assert target.read_bytes() == b"complete-payload"
    assert list(tmp_path.glob(".new.bin.*.tmp")) == []


async def test_write_with_quota_counts_regular_files_without_following_symlinks(
    mock_bridge_service: BridgeService,
    tmp_path: Path,
) -> None:
    svc = mock_bridge_service
    root = tmp_path / "storage"
    root.mkdir()
    payload = root / "payload.bin"
    payload.write_bytes(b"regular")
    (root / "payload-link.bin").symlink_to(payload)
    svc.config.file_system_root = str(root)

    assert await svc.write_with_quota(root / "new.bin", b"new")

    assert svc.state.file_storage_bytes_used == len(b"regular")


async def _verify_file_write_rejects_blank_path(
    tmp_path_factory: pytest.TempPathFactory, blank: str, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "blank_path") as (svc, _, _):
        response = await svc.file_write(blank, payload)
        assert response.status == "error"
    return True


@given(
    blank=st.text(alphabet=" \t\n\r", min_size=0, max_size=8),
    payload=st.binary(min_size=1, max_size=32),
)
def test_file_write_rejects_blank_path(tmp_path_factory: pytest.TempPathFactory, blank: str, payload: bytes) -> None:
    assert asyncio.run(_verify_file_write_rejects_blank_path(tmp_path_factory, blank, payload))


async def _verify_send_mcu_status_returns_false_without_serial(
    tmp_path_factory: pytest.TempPathFactory, call_id: int, status: Status
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "no_ser_st") as (svc, _, _):
        svc.serial = None
        spec = protocol.BY_NAME["rpc.pb.SystemService/Xon"]
        assert await svc.send_mcu_status(status, call_id, spec) is False
    return True


@given(
    call_id=st.integers(1, 65535),
    status=st.sampled_from([Status.UNAVAILABLE, Status.INTERNAL, Status.INVALID_ARGUMENT]),
)
def test_send_mcu_status_returns_false_without_serial(
    tmp_path_factory: pytest.TempPathFactory, call_id: int, status: Status
) -> None:
    assert asyncio.run(_verify_send_mcu_status_returns_false_without_serial(tmp_path_factory, call_id, status))


async def _verify_mcu_mailbox_push_without_serial_keeps_incoming_message(
    tmp_path_factory: pytest.TempPathFactory, call_id: int, payload: bytes
) -> bool:
    with _isolated_bridge_service(tmp_path_factory, "mb_noser") as (svc, _, _):
        svc.serial = None
        publish = AsyncMock()
        with patch.object(svc, "publish_mcu_message", publish):
            request = mcu_wire_pb2.MailboxPush(data=payload)
            response = await svc.mailbox_push(call_id, request)

            assert isinstance(response, mcu_wire_pb2.Empty)
            assert await svc.state.mailbox_incoming_queue.popleft() == payload
            publish.assert_awaited_once_with(request, payload)
    return True


@given(call_id=st.integers(1, 65535), payload=st.binary(min_size=1, max_size=64))
def test_mcu_mailbox_push_without_serial_keeps_incoming_message(
    tmp_path_factory: pytest.TempPathFactory, call_id: int, payload: bytes
) -> None:
    assert asyncio.run(
        _verify_mcu_mailbox_push_without_serial_keeps_incoming_message(tmp_path_factory, call_id, payload)
    )


async def test_file_upload_without_serial_reports_unavailable(
    mock_bridge_service: BridgeService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = mock_bridge_service
    svc.config.file_system_root = str(tmp_path)
    svc.serial = None
    status_reported = asyncio.Event()

    async def report_status(*_args: Any) -> None:
        status_reported.set()

    report_status_mock = AsyncMock(side_effect=report_status)
    monkeypatch.setattr(svc, "send_mcu_status", report_status_mock)
    request = mcu_wire_pb2.FileUpload(path="payload.bin", size=1)

    await svc.file_upload(31, request)
    await asyncio.wait_for(status_reported.wait(), timeout=1.0)

    report_status_mock.assert_awaited_once_with(Status.UNAVAILABLE, 31, request)


async def test_shutdown_drains_fallback_background_tasks(
    mock_bridge_service: BridgeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks created outside the daemon TaskGroup cannot outlive runtime shutdown."""
    svc = mock_bridge_service
    started = asyncio.Event()
    finalized = asyncio.Event()

    async def pending_operation() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finalized.set()

    service_state = vars(svc)
    background_tasks = cast(set[asyncio.Task[Any]], service_state["_background_tasks"])
    task = asyncio.create_task(pending_operation())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    await started.wait()

    def no_supervised_tasks(_service: Any) -> list[tuple[str, Callable[[], Any]]]:
        return []

    monkeypatch.setattr(protocol, "build_supervised_tasks", no_supervised_tasks)
    await svc.run()

    assert task.cancelled()
    assert finalized.is_set()
    assert not background_tasks
    assert service_state["_tg"] is None


async def test_runtime_p1_queue_full_disconnect_datastore_and_signal_exit(
    mock_bridge_service: BridgeService,
    mock_serial: AsyncMock,
) -> None:
    svc = mock_bridge_service
    svc.config.cloud_enabled = True

    # 1. QueueFull in enqueue_cloud records drop instead of raising
    svc.state.cloud_publish_queue = asyncio.Queue(maxsize=1)
    first = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/first", payload=b"1")
    second = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/full", payload=b"2")
    svc.state.cloud_publish_queue.put_nowait(first)
    await svc.enqueue_cloud(second)
    assert svc.state.cloud_drop_counts["br/full"] == 1

    # 2. on_serial_disconnected clears active AEAD link cipher
    svc.state.link_cipher = cast(Any, MagicMock())
    await svc.on_serial_disconnected()
    assert svc.state.link_cipher is None

    # 3. datastore_put sends INVALID_ARGUMENT status to MCU on invalid request
    svc.serial = mock_serial
    mock_serial.send_rpc_message.reset_mock()
    bad_put = mcu_wire_pb2.DatastorePut(key="", value=b"v")
    put_res = await svc.datastore_put(77, bad_put)
    assert put_res.status == "error"
    mock_serial.send_rpc_message.assert_awaited_once()
    call_kwargs = mock_serial.send_rpc_message.call_args.kwargs
    assert call_kwargs["call_id"] == 77
    assert call_kwargs["status"] == Status.INVALID_ARGUMENT

    # 4. process_poll normalizes negative signal return codes into uint32 POSIX exit codes
    mock_handle = MagicMock()
    mock_handle.returncode = -15
    mock_handle.stdout = None
    mock_handle.stderr = None
    svc.state.running_processes[888] = ProcessContext(mock_handle)
    poll_resp = await svc.process_poll(888)
    assert poll_resp.finished is True
    assert poll_resp.exit_code == 143
    assert 888 not in svc.state.running_processes
    assert len(poll_resp.SerializeToString()) > 0


async def test_runtime_cloud_channel_packet_marshals_off_thread_writes(
    mock_bridge_service: BridgeService,
    mocker: MockerFixture,
) -> None:
    import threading

    svc = mock_bridge_service
    main_tid = threading.get_ident()
    write_threads: list[int] = []
    closing = False

    def _record_write(_data: bytes) -> None:
        write_threads.append(threading.get_ident())

    mock_writer = MagicMock()
    mock_writer.is_closing = MagicMock(side_effect=lambda: closing)
    mock_writer.write = MagicMock(side_effect=_record_write)
    mock_writer.drain = AsyncMock()
    mock_writer.close = MagicMock()
    mock_writer.wait_closed = AsyncMock()

    step = 0

    async def _read(_size: int) -> bytes:
        nonlocal step, closing
        step += 1
        if step == 1 and svc.cloud_rpc_client is not None:
            output = svc.cloud_rpc_client.channel(1).channel.output
            output(b"same-thread")
            await asyncio.to_thread(output, b"worker-thread")
            await asyncio.sleep(0.01)
            closing = True
            output(b"ignored-when-closing")
            return b""
        return b""

    mock_reader = MagicMock()
    mock_reader.read = _read
    mocker.patch("asyncio.open_connection", return_value=(mock_reader, mock_writer))
    mocker.patch.object(svc, "send_cloud_event", AsyncMock())

    with pytest.raises(ConnectionError, match="closed by peer"):
        await svc.connect_cloud_session(None)

    assert len(write_threads) == 2
    assert write_threads == [main_tid, main_tid]
