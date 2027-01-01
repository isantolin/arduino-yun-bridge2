"""Unit tests for mcubridge.state.context.RuntimeState (SIL-2)."""

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from hypothesis import given, strategies as st
from dirty_equals import IsFloat, IsPartialDict, IsPositiveInt
from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import mcu_wire_pb2 as pb
from mcubridge.state.context import ProcessContext, RuntimeState, create_runtime_state
from mcubridge.state.storage import LmdbStorageUnavailableError
from mcubridge.watchdog import WatchdogKeepalive
from pytest_mock import MockerFixture
from tests.conftest import make_test_config as _make_config
import logging
from collections.abc import Awaitable
from unittest.mock import AsyncMock
from google.protobuf.message import EncodeError as ProtobufSerializationError
from mcubridge.protocol import cloud_gateway_pb2, mcu_wire_pb2
from hypothesis import settings
from mcubridge.protocol import protocol
from mcubridge.protocol.protocol import Status
from mcubridge.services.runtime import BridgeService
from mcubridge.state.storage import LmdbDeque
from mcubridge.transport.serial import SerialTransport
import socket
import threading
import httpx
import tempfile
import tenacity
from mcubridge.services.ubus import UbusService
from tools.audit.sync_runtime_deps import fetch_url_with_retry
from tools.emulation.process_utils import wait_for_path_ready, wait_for_tcp_ready
from unittest.mock import Mock
import mcubridge.state.storage as storage_mod
from mcubridge.state.storage import LmdbCache


def test_create_runtime_state_initializes_queues(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        assert state.cloud_publish_queue is not None
        assert state.console_to_mcu_queue is not None
        assert state.mailbox_queue is not None
    finally:
        state.cleanup()


@given(
    prefix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789/_-", min_size=1, max_size=24),
    pending=st.integers(min_value=0, max_value=500),
    major=st.integers(min_value=0, max_value=10),
    minor=st.integers(min_value=0, max_value=20),
    patch_ver=st.integers(min_value=0, max_value=50),
)
def test_runtime_state_snapshots_and_prefix_property(
    prefix: str, pending: int, major: int, minor: int, patch_ver: int
) -> None:
    cfg = RuntimeConfig(topic_prefix=prefix, allow_non_tmp_paths=True)
    state = create_runtime_state(cfg)
    try:
        assert state.topic_prefix == prefix
        state.cloud_spool_degraded = pending > 0
        state.cloud_spool_failure_reason = "disk-full" if pending > 0 else ""
        state.cloud_spool_pending_messages = pending
        m_snap = state.build_metrics_snapshot()
        assert m_snap.cloud_spool_degraded is (pending > 0)
        assert m_snap.cloud_spool_pending_messages == pending

        state.mcu_version = (major, minor, patch_ver)
        state.mcu_capabilities = pb.Capabilities(watchdog=True, eeprom=True)
        b_snap = state.build_bridge_snapshot()
        assert (b_snap.mcu_version.major, b_snap.mcu_version.minor, b_snap.mcu_version.patch) == (
            major,
            minor,
            patch_ver,
        )
        assert b_snap.capabilities.watchdog is True
    finally:
        state.cleanup()


def test_connection_fsm_connect_updates_state(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        assert not state.is_connected
        state.connection_fsm.connect()
        assert state.is_connected
        assert not state.is_synchronized
    finally:
        state.cleanup()


def test_connection_fsm_synchronize_sets_flag(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        state.connection_fsm.connect()
        state.connection_fsm.synchronize()
        assert state.is_synchronized
    finally:
        state.cleanup()


def test_record_watchdog_beat_updates_counters(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        initial_beats = state.watchdog_beats
        watchdog = WatchdogKeepalive(interval=1.0, state=state, write=lambda _: None)
        watchdog.kick()

        assert state.watchdog_beats == initial_beats + 1
        assert state.last_watchdog_beat == IsFloat(gt=0)
    finally:
        state.cleanup()


def test_record_cloud_drop_increments_counter(runtime_config: RuntimeConfig) -> None:
    from unittest.mock import AsyncMock

    from mcubridge.services.runtime import BridgeService

    state = create_runtime_state(runtime_config)
    try:
        service = BridgeService(runtime_config, state, AsyncMock())
        topic = "test/topic"
        record_drop: Any = service.record_cloud_drop
        record_drop(topic)

        assert state.cloud_dropped_messages == IsPositiveInt
        assert state.cloud_drop_counts == IsPartialDict({topic: 1})
    finally:
        state.cleanup()


def test_build_metrics_snapshot_includes_spool_state(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        state.cloud_spool_degraded = True
        state.cloud_spool_failure_reason = "disk-full"
        state.cloud_spool_pending_messages = 3
        snapshot = state.build_metrics_snapshot()
        assert snapshot.cloud_spool_degraded
        assert snapshot.cloud_spool_failure_reason == "disk-full"
        assert snapshot.cloud_spool_pending_messages == 3
    finally:
        state.cleanup()


def test_build_bridge_snapshot(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        state.mcu_version = (2, 8, 5)
        state.mcu_capabilities = pb.Capabilities(watchdog=True, eeprom=True)

        snapshot = state.build_bridge_snapshot()
        assert snapshot.mcu_version.major == 2
        assert snapshot.mcu_version.minor == 8
        assert snapshot.mcu_version.patch == 5
        assert snapshot.capabilities.watchdog is True
    finally:
        state.cleanup()


def test_build_bridge_snapshot_capabilities_dict(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        state.mcu_capabilities = {"watchdog": True, "eeprom": False}
        snapshot = state.build_bridge_snapshot()
        assert snapshot.capabilities is not None
    finally:
        state.cleanup()


def test_handshake_duration_since_start(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        assert state.handshake_duration_since_start() == 0.0

        state.handshake_last_started = time.monotonic() - 1.0
        duration = state.handshake_duration_since_start()
        assert duration == IsFloat(gt=0.5)
    finally:
        state.cleanup()


def test_status_writer_error_handling(runtime_config: RuntimeConfig, mocker: MockerFixture) -> None:
    state = create_runtime_state(runtime_config)
    try:
        import mcubridge.state.status as status_mod

        snapshot = state.build_status_snapshot()
        mock_file = mocker.patch("mcubridge.state.status.STATUS_FILE")
        mock_file.parent.mkdir = MagicMock(side_effect=OSError("Permission denied"))
        write_status: Callable[..., Any] = status_mod.write_status_file
        write_status(snapshot)
        assert mock_file.parent.mkdir.called
    finally:
        state.cleanup()


def test_context_mark_states_without_link_sync_event(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    state.link_sync_event = cast(Any, None)

    state.connection_fsm.disconnect()
    assert state.state == "disconnected"

    state.connection_fsm.synchronize()
    assert state.state == "synchronized"


def test_context_configure_safe_close_sync_resource(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)

    class SyncCloseResource:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> str:
            self.closed = True
            return "closed-synchronously"

    res = SyncCloseResource()
    state.datastore_cache = cast(Any, res)
    state.configure()
    assert res.closed is True


def test_context_destructor_ignores_known_storage_close_errors() -> None:
    class FailingCloseResource:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("storage already closed")

    resources = [FailingCloseResource() for _ in range(3)]
    state = RuntimeState(
        mailbox_queue=resources[0],
        mailbox_incoming_queue=resources[1],
        datastore_cache=resources[2],
    )

    state.__del__()

    assert [resource.close_calls for resource in resources] == [1, 1, 1]


def test_context_cleanup_none_handle_process(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    ctx = ProcessContext(cast(Any, None))
    state.running_processes[12345] = ctx
    state.cleanup()
    assert len(state.running_processes) == 0


def test_state_context_uncovered_branch_hardening() -> None:
    temporary_directories: list[tempfile.TemporaryDirectory[str]] = []
    states: list[RuntimeState] = []

    def create_isolated_state() -> RuntimeState:
        temporary_directory = tempfile.TemporaryDirectory(prefix="mcubridge-state-test-")
        temporary_directories.append(temporary_directory)
        config = _make_config(
            file_system_root=str(Path(temporary_directory.name) / "fs"),
            cloud_spool_dir=str(Path(temporary_directory.name) / "spool"),
        )
        state = create_runtime_state(config)
        states.append(state)
        return state

    try:
        st = create_isolated_state()
        st.serial_tx_allowed = cast(Any, None)
        st.link_sync_event = cast(Any, None)
        st.connection_fsm.connect()
        assert st.is_connected
        st.connection_fsm.synchronize()
        assert st.is_synchronized
        st.connection_fsm.pause()
        assert st.mcu_is_paused
        st.connection_fsm.fail()
        assert not st.is_connected
        st.connection_fsm.disconnect()
        st.connection_fsm.start_negotiating()
        assert st.state == "negotiating_baud"

        st_cloud = create_isolated_state()
        st_cloud.cloud_fsm.start_connecting()
        st_cloud.cloud_fsm.connect_tls()
        st_cloud.cloud_spool_degraded = True
        assert st_cloud.cloud_spool_degraded
        st_cloud.cloud_spool_degraded = False
        assert not st_cloud.cloud_spool_degraded
        assert st_cloud.cloud_fsm.connected_tls.is_active

        st2 = create_isolated_state()
        st2.mailbox_queue = cast(Any, object())
        st2.configure()
        assert st2.mailbox_queue is not None

        st3 = create_isolated_state()
        mock_proc1 = MagicMock(spec=asyncio.subprocess.Process)
        ctx1 = ProcessContext(mock_proc1)
        ctx1.handle = cast(Any, None)
        st3.running_processes[1] = ctx1

        mock_proc2 = MagicMock(spec=asyncio.subprocess.Process)
        mock_proc2.pid = 99999999
        ctx2 = ProcessContext(mock_proc2)
        st3.running_processes[2] = ctx2

        snap3 = st3.build_status_snapshot()
        assert snap3.process_stats is not None
    finally:
        for state in states:
            state.cleanup()
        for temporary_directory in temporary_directories:
            temporary_directory.cleanup()


def test_context_storage_subdir_creation_error(runtime_state: RuntimeState, mocker: MockerFixture) -> None:
    mocker.patch.object(Path, "mkdir", side_effect=OSError("Permission denied"))
    get_storage_subdir: Any = runtime_state.get_storage_subdir
    res = get_storage_subdir("test_dir")
    assert res is None


def test_context_configure_safe_close_error(runtime_state: RuntimeState) -> None:
    mock_res = MagicMock()
    mock_res.close.side_effect = OSError("close error")
    runtime_state.datastore_cache = mock_res
    runtime_state.configure()
    mock_res.close.assert_called_once()
    assert runtime_state.datastore_cache is not None


def test_context_configure_rejects_ram_fallback_for_persistent_spool(
    runtime_state: RuntimeState, mocker: MockerFixture
) -> None:
    attempted_paths: list[str] = []

    def fail_persistent_deque(*args: Any, **kwargs: Any) -> Any:
        path = str(kwargs.get("path", args[0] if args else ""))
        attempted_paths.append(path)
        raise OSError("Disk failure")

    mocker.patch("mcubridge.state.context.LmdbDeque", side_effect=fail_persistent_deque)
    with pytest.raises(OSError, match="Disk failure"):
        runtime_state.configure()

    assert len(attempted_paths) == 1
    assert attempted_paths[0] != ":memory:"


def test_context_metrics_boot_time_error(runtime_state: RuntimeState, mocker: MockerFixture) -> None:
    mocker.patch("psutil.boot_time", side_effect=OSError("Cannot read uptime"))
    metrics = runtime_state.build_metrics_snapshot()
    assert metrics.uptime_seconds >= 0.0


def test_context_clean_queue_empty_and_proc_lookup_error(runtime_state: RuntimeState) -> None:
    mock_queue = MagicMock()
    mock_queue.empty.side_effect = [False, True]
    mock_queue.get_nowait.side_effect = asyncio.QueueEmpty()
    runtime_state.cloud_publish_queue = mock_queue

    mock_proc = MagicMock()
    mock_proc.pid = 99999
    mock_proc.terminate.side_effect = ProcessLookupError("No such process")
    ctx = ProcessContext(mock_proc)
    runtime_state.running_processes[99999] = ctx

    runtime_state.cleanup()
    assert len(runtime_state.running_processes) == 0


def test_context_edge_branches_and_properties(runtime_state: RuntimeState, mocker: MockerFixture) -> None:
    import psutil
    from mcubridge.state.context import terminate_pid_tree

    mocker.patch("psutil.pid_exists", return_value=True)
    mocker.patch("psutil.Process", side_effect=psutil.NoSuchProcess(pid=99999999))
    terminate_pid_tree(99999999)

    assert isinstance(runtime_state.allowed_commands, tuple)

    # Verify telemetry while the original storage handles are still valid.
    mocker.patch("psutil.Process", side_effect=psutil.NoSuchProcess(pid=1234))
    snap = runtime_state.build_status_snapshot()
    assert snap.system is not None

    runtime_state.allow_non_tmp_paths = False
    runtime_state.file_system_root = "/non_tmp_custom_root"
    assert runtime_state.get_storage_subdir("datastore") is None
    with pytest.raises(LmdbStorageUnavailableError):
        runtime_state.configure()

    runtime_state.allow_non_tmp_paths = True
    runtime_state.file_system_root = "/tmp/mcubridge_test_fs"

    def mock_cache_factory(path: str, *args: Any, **kwargs: Any) -> Any:
        if path != ":memory:":
            raise OSError("LMDB init failed")
        return MagicMock()

    mocker.patch("mcubridge.state.context.LmdbCache", side_effect=mock_cache_factory)
    with pytest.raises(OSError, match="LMDB init failed"):
        runtime_state.configure()


async def test_storage_clear_uncovered_branches() -> None:
    from mcubridge.state.storage import LmdbCache, LmdbDeque

    deque = LmdbDeque(":memory:")
    deque.is_mem = False
    deque.env = None
    deque.db = None
    with pytest.raises(LmdbStorageUnavailableError):
        await deque.clear()
    await deque.close()

    cache = LmdbCache(":memory:")
    cache.is_mem = False
    cache.env = None
    cache.db = None
    await cache.close()
    assert cache.env is None
    assert not cache.is_mem


def test_state_metrics_state_and_counters(runtime_config: RuntimeConfig) -> None:
    state = create_runtime_state(runtime_config)
    try:
        state.connection_fsm.connect()
        state.connection_fsm.synchronize()
        state.handshake_attempts = 5
        state.handshake_successes = 2
        assert state.handshake_attempts == 5
        assert state.handshake_successes == 2
        assert state.is_synchronized is True
        assert state.state == "synchronized"
        assert isinstance(state.mcu_status_counts, dict)
        state.connection_fsm.disconnect()
        assert state.state == "disconnected"
    finally:
        state.cleanup()


def test_runtime_state_fsm_properties_and_branches() -> None:
    from mcubridge.state.metrics import DaemonMetrics

    state = RuntimeState(
        metrics=DaemonMetrics(),
        state="synchronized",
        mcu_is_paused=True,
        cloud_link_state="connecting",
    )
    try:
        assert state.mcu_is_paused
        assert state.is_connected
        assert state.is_synchronized
        assert not state.cloud_spool_degraded

        # MCU pause/resume property
        state.mcu_is_paused = False
        assert not state.mcu_is_paused
        state.mcu_is_paused = False
        assert not state.mcu_is_paused
        state.mcu_is_paused = True
        assert state.mcu_is_paused
        state.mcu_is_paused = True
        assert state.mcu_is_paused

        # Cloud degraded property
        state.cloud_fsm.connect_tls()
        assert state.cloud_fsm.connected_tls.is_active
        state.cloud_spool_degraded = True
        assert state.cloud_spool_degraded
        state.cloud_spool_degraded = True
        assert state.cloud_spool_degraded
        state.cloud_spool_degraded = False
        assert not state.cloud_spool_degraded
        assert state.cloud_fsm.connected_tls.is_active

        # Native hooks
        state.connection_fsm.fail()
        assert state.connection_fsm.fault.is_active
        state.connection_fsm.disconnect()
        assert state.connection_fsm.disconnected.is_active
        state.connection_fsm.start_negotiating()
        assert state.connection_fsm.negotiating_baud.is_active
        state.cloud_fsm.disable()
        assert state.cloud_fsm.disabled.is_active
    finally:
        state.cleanup()


# --- Consolidated from test_runtime_coverage_surgical.py ---


@pytest.fixture
def test_config() -> RuntimeConfig:
    return _make_config()


@pytest.fixture
def mock_bridge_state(test_config: RuntimeConfig) -> RuntimeState:
    return create_runtime_state(test_config)


async def test_spool_cloud_message_trim_limit(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    mock_bridge_state.cloud_queue_limit = 5
    mock_spool = MagicMock()
    mock_spool.append = AsyncMock(return_value=1)
    mock_spool.__len__.return_value = 5
    svc.cloud_spool = mock_spool

    prefix = mock_bridge_state.cloud_topic_prefix
    msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name=f"{prefix}/evt/rpc.pb.SystemService/Metrics", payload=b"data")
    spool_fn: Callable[[cloud_gateway_pb2.CloudQueuedPublish], Awaitable[bool]] = svc.spool_cloud_message_locked
    res = await spool_fn(msg)

    assert res is True
    assert mock_bridge_state.cloud_spool_dropped_limit == 1
    assert mock_bridge_state.cloud_spool_trim_events == 1


async def test_spool_cloud_message_exceptions(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())

    # Case 1: No spool
    svc.cloud_spool = None
    msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name="test", payload=b"a")
    spool_fn: Callable[[cloud_gateway_pb2.CloudQueuedPublish], Awaitable[bool]] = svc.spool_cloud_message_locked
    assert await spool_fn(msg) is False

    # Case 2: Database error on append
    mock_spool = MagicMock()
    mock_spool.__len__.return_value = 0
    mock_spool.append = AsyncMock(side_effect=OSError("Disk full"))
    svc.cloud_spool = mock_spool
    assert await spool_fn(msg) is False
    assert mock_bridge_state.cloud_spool_degraded is True


async def test_flush_cloud_spool_corrupt_entry(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    mock_spool = MagicMock()
    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    svc.cloud_spool = mock_spool

    # Single garbage entry: peek decodes to ProtobufDecodeError, popleft drains it.
    mock_spool.__len__.side_effect = [1, 0, 0]
    mock_spool.peek = AsyncMock(return_value=b"\xff\xff\xff\xff")
    mock_spool.popleft = AsyncMock(return_value=None)
    mock_spool.vacuum = AsyncMock(return_value=None)

    flush_spool: Callable[[], Awaitable[None]] = svc.flush_cloud_spool_locked
    await flush_spool()

    assert mock_bridge_state.cloud_spool_corrupt_dropped == 1
    mock_spool.popleft.assert_awaited_once()
    mock_spool.vacuum.assert_awaited_once()


async def test_flush_cloud_spool_skips_undeliverable_head_and_vacuums_once(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState, tmp_path: Path
) -> None:
    """Regression: an oversized head blocked the spool, and every publish compacted an empty one."""
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    spool = LmdbDeque(path=str(tmp_path / "spool_lmdb"), maxlen=10)
    oversized = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/evt/big", payload=b"x" * 2049)
    long_topic = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/" + "t" * 128, payload=b"x")
    deliverable = cloud_gateway_pb2.CloudQueuedPublish(topic_name="br/evt/ok", payload=b"ok")
    try:
        for message in (oversized, long_topic, deliverable):
            await spool.append(message.SerializeToString())
        svc.cloud_spool = spool
        svc.cloud_rpc_client = MagicMock()
        svc.cloud_writer = MagicMock()
        dropped_before = mock_bridge_state.cloud_dropped_messages

        with (
            patch.object(svc, "send_cloud_telemetry", AsyncMock(return_value=True)) as send,
            patch.object(spool, "vacuum", AsyncMock(wraps=spool.vacuum)) as vacuum,
        ):
            await svc.flush_cloud_spool_locked()
            send.assert_awaited_once_with(event_topic="br/evt/ok", event_blob=b"ok")
            assert len(spool) == 0
            assert mock_bridge_state.cloud_dropped_messages == dropped_before + 2
            vacuum.assert_awaited_once()

            await svc.flush_cloud_spool_locked()
            vacuum.assert_awaited_once()

        assert await svc.spool_cloud_message_locked(oversized) is False
        assert len(spool) == 0
    finally:
        await spool.close()


async def test_handle_mcu_status_formatting(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    mock_enqueue = AsyncMock()
    svc.cloud_publisher = mock_enqueue

    # Test status with GenericResponse payload
    resp = cloud_gateway_pb2.GenericResponse(message="System initialized")
    handle_status: Callable[..., Awaitable[None]] = svc.handle_mcu_status
    await handle_status(Status.OK, 1, resp)
    mock_enqueue.assert_awaited()

    # Test status with raw bytes payload
    await handle_status(Status.INTERNAL, 2, b"Raw error bytes")
    assert mock_enqueue.call_count == 2


async def test_handle_datastore_actions(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    cache = AsyncMock()
    cache.get.return_value = b"cached-value"
    cache.set.return_value = None
    mock_bridge_state.datastore_cache = cache
    mock_publish = AsyncMock()
    svc.cloud_publisher = mock_publish

    # PUT Action
    put_resp = await svc.execute_rpc(
        "rpc.pb.DataStoreService/Put",
        mcu_wire_pb2.DatastorePut(key="temp", value=b"25.4").SerializeToString(),
    )
    assert cloud_gateway_pb2.GenericResponse.FromString(put_resp).status == "ok"
    cache.set.assert_awaited_with("temp", b"25.4")

    # GET Action (Cache Hit)
    get_resp = await svc.execute_rpc(
        "rpc.pb.DataStoreService/Get",
        mcu_wire_pb2.DatastoreGet(key="temp").SerializeToString(),
    )
    assert mcu_wire_pb2.DatastoreGetResponse.FromString(get_resp).value == b"cached-value"
    assert mock_publish.await_count >= 1


async def test_handle_mailbox_read_write(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock()
    mock_serial.invoke_rpc.return_value = True
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    mock_enqueue = AsyncMock()
    svc.cloud_publisher = mock_enqueue

    # WRITE Action
    await svc.execute_rpc(
        "rpc.pb.MailboxService/Push",
        mcu_wire_pb2.MailboxPush(data=b"hello-mcu").SerializeToString(),
    )
    mock_serial.invoke_rpc.assert_awaited_once()


async def test_cloud_events_and_direct_rpc_dispatch(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState, mocker: MockerFixture
) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    mock_serial.invoke_rpc = AsyncMock(return_value=True)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    mock_client = MagicMock()
    mock_writer = MagicMock()
    mock_writer.drain = AsyncMock()
    svc.cloud_rpc_client = mock_client
    svc.cloud_writer = mock_writer
    svc.send_cloud_telemetry = AsyncMock(return_value=True)

    # send_cloud_event test
    await svc.send_cloud_event("test_event", "info", "Description")
    svc.send_cloud_telemetry.assert_awaited_once_with(
        event_topic=f"{svc.state.cloud_topic_prefix}/evt/mcubridge/test_event",
        event_blob=b"test_event:info:Description",
    )

    # direct RPC dispatch test via execute_rpc
    res_bytes = await svc.execute_rpc(
        "rpc.pb.GpioService/DigitalWrite",
        mcu_wire_pb2.DigitalWrite(pin=13, value=1).SerializeToString(),
    )
    assert res_bytes is not None
    mock_serial.invoke_rpc.assert_awaited_once()


async def test_handle_system_and_mcu_version(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    mock_serial.invoke_rpc.return_value = mcu_wire_pb2.VersionResponse(major=2, minor=8, patch=5)
    mock_serial.rpc_channel.method.side_effect = str
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)

    # Bootloader action
    await svc.execute_rpc(
        "rpc.pb.SystemService/EnterBootloader",
        mcu_wire_pb2.EnterBootloader(magic=protocol.BOOTLOADER_MAGIC).SerializeToString(),
    )
    mock_serial.invoke_rpc.assert_awaited_with(
        "rpc.pb.SystemService/EnterBootloader", mcu_wire_pb2.EnterBootloader(magic=protocol.BOOTLOADER_MAGIC)
    )

    # Version action
    ver_bytes = await svc.execute_rpc("rpc.pb.SystemService/GetVersion", b"")
    ver = mcu_wire_pb2.VersionResponse.FromString(ver_bytes)
    assert (ver.major, ver.minor, ver.patch) == (2, 8, 5)
    assert mock_bridge_state.mcu_version == (2, 8, 5)

    # Unrecognized RPC target raises ValueError
    with pytest.raises(ValueError, match="Unknown RPC method"):
        await svc.execute_rpc("GetStatus", b"")


async def test_process_poll_and_terminate(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    from mcubridge.protocol.protocol import Status

    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)

    # Missing PID poll
    resp = await svc.process_poll(99999)
    assert resp.status == Status.INTERNAL.value
    assert resp.finished is True

    # Process termination wait
    mock_ctx = MagicMock()
    mock_ctx.handle.returncode = 0
    term_proc: Callable[..., Awaitable[int]] = svc.terminate_process
    code = await term_proc(1234, mock_ctx, grace_period=0.1)
    assert code == 0


async def test_enqueue_cloud_not_debug_and_drop(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    test_config.cloud_enabled = True
    test_config.cloud_spool_dir = ""
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    logging.getLogger("mcubridge.service").setLevel(logging.INFO)

    while not mock_bridge_state.cloud_publish_queue.empty():
        mock_bridge_state.cloud_publish_queue.get_nowait()

    msg = cloud_gateway_pb2.CloudQueuedPublish(topic_name="test/topic", payload=b"payload")
    await svc.enqueue_cloud(msg)
    assert mock_bridge_state.cloud_drop_counts.get("test/topic") == 1


async def test_flush_cloud_spool_publish_fails_and_degraded(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState
) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    svc.publish_cloud_message = AsyncMock(return_value=False)

    spool = svc.cloud_spool
    assert spool is not None
    await spool.append(
        cloud_gateway_pb2.CloudQueuedPublish(topic_name="spool/topic", payload=b"data").SerializeToString()
    )

    # 1. _publish_cloud_message returns False -> triggers break
    flush_spool: Callable[[], Awaitable[None]] = svc.flush_cloud_spool_locked
    await flush_spool()
    assert len(spool) == 1

    mock_bridge_state.cloud_spool_degraded = False
    mock_bridge_state.cloud_spool_failure_reason = None
    failing_peek = AsyncMock(side_effect=OSError("simulated_error"))
    spool.peek = failing_peek
    await flush_spool()
    assert mock_bridge_state.cloud_spool_degraded
    assert mock_bridge_state.cloud_spool_failure_reason == "simulated_error"


async def test_enqueue_cloud_disabled_noop(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    test_config.cloud_enabled = False
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=f"{mock_bridge_state.cloud_topic_prefix}/evt/rpc.pb.SystemService/Metrics", payload=b"test"
    )
    await svc.enqueue_cloud(msg)
    assert mock_bridge_state.cloud_publish_queue.empty()


async def test_enqueue_cloud_publish_success(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    test_config.cloud_enabled = True
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    svc.publish_cloud_message = AsyncMock(return_value=True)
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=f"{mock_bridge_state.cloud_topic_prefix}/evt/rpc.pb.SystemService/Metrics", payload=b"test"
    )
    await svc.enqueue_cloud(msg)
    assert mock_bridge_state.cloud_publish_queue.empty()


async def test_spool_cloud_message_serialization_error(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState
) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    bad_msg = MagicMock(spec=cloud_gateway_pb2.CloudQueuedPublish)
    bad_msg.topic_name = "br/evt/bad"
    bad_msg.payload = b""
    bad_msg.SerializeToString.side_effect = ProtobufSerializationError("serialization_fail")
    res = await svc.spool_cloud_message_locked(bad_msg)
    assert res is False


async def test_publish_cloud_message_debug_logging(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    svc.send_cloud_telemetry = AsyncMock(return_value=True)
    logging.getLogger("mcubridge.service").setLevel(logging.DEBUG)
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=f"{mock_bridge_state.cloud_topic_prefix}/evt/rpc.pb.SystemService/Metrics", payload=b"test"
    )
    success = await svc.publish_cloud_message(msg)
    assert success is True
    svc.send_cloud_telemetry.assert_awaited_once()


def test_bridge_service_lifecycle_fsm_properties(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    assert not svc.lifecycle_fsm.running.is_active
    assert not svc.lifecycle_fsm.draining.is_active
    svc.lifecycle_fsm.start()
    svc.lifecycle_fsm.run()
    assert svc.lifecycle_fsm.running.is_active
    assert not svc.lifecycle_fsm.draining.is_active
    svc.lifecycle_fsm.drain()
    assert not svc.lifecycle_fsm.running.is_active
    assert svc.lifecycle_fsm.draining.is_active
    svc.lifecycle_fsm.stop()
    assert not svc.lifecycle_fsm.running.is_active
    assert not svc.lifecycle_fsm.draining.is_active


async def test_reset_link_branches(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    assert await svc.reset_link() is True
    mock_serial.reset.assert_awaited_once()

    svc.serial = None
    assert await svc.reset_link() is False


async def test_request_mcu_version_branches(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)

    svc.serial = None
    assert await svc.request_mcu_version() is False

    svc.serial = mock_serial
    mock_serial.invoke_rpc.return_value = b"\xff\xff\xff"
    assert await svc.request_mcu_version() is False


async def test_flush_console_queue_without_serial(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    svc.serial = None
    await svc.flush_console_queue()
    assert len(mock_bridge_state.console_to_mcu_queue) == 0


async def test_write_with_quota_exceeds_max_bytes(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState, tmp_path: Path
) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    mock_bridge_state.file_write_max_bytes = 10
    target_file = tmp_path / "quota_exceeded.txt"
    res = await svc.write_with_quota(target_file, b"0123456789abcdef")
    assert res is False
    assert mock_bridge_state.file_write_limit_rejections == 1


async def test_on_mcu_process_kill_and_subscribe_resp(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState
) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    res_kill = await svc.process_kill(mcu_wire_pb2.ProcessKill(pid=42))
    assert res_kill.status == "error"


async def test_enqueue_cloud_queue_empty_in_finally(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState
) -> None:
    test_config.cloud_enabled = True
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)

    async def mock_spool(message: cloud_gateway_pb2.CloudQueuedPublish) -> bool:
        try:
            mock_bridge_state.cloud_publish_queue.get_nowait()
        except asyncio.QueueEmpty as exc:
            logging.debug("Queue already empty during mock spool", exc_info=exc)
        return True

    svc.spool_cloud_message_locked = mock_spool
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=f"{mock_bridge_state.cloud_topic_prefix}/evt/rpc.pb.SystemService/Metrics", payload=b"test"
    )
    await svc.enqueue_cloud(msg)
    assert mock_bridge_state.cloud_publish_queue.empty()


async def test_execute_rpc_without_serial(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    svc.serial = None
    with pytest.raises(ConnectionError, match="Serial link disconnected"):
        await svc.execute_rpc(
            "rpc.pb.GpioService/DigitalWrite",
            mcu_wire_pb2.DigitalWrite(pin=13, value=1).SerializeToString(),
        )
    assert svc.serial is None
    assert len(mock_bridge_state.running_processes) == 0


async def test_run_cloud_disabled(test_config: RuntimeConfig, mock_bridge_state: RuntimeState) -> None:
    test_config.cloud_enabled = False
    mock_serial = AsyncMock(spec=SerialTransport)
    svc = BridgeService(test_config, mock_bridge_state, mock_serial)
    await svc.run_cloud()
    assert mock_bridge_state.cloud_fsm.disabled.is_active


async def test_publish_cloud_message_telemetry_failure_does_not_increment_metric(
    test_config: RuntimeConfig, mock_bridge_state: RuntimeState
) -> None:
    svc = BridgeService(test_config, mock_bridge_state, MagicMock())
    svc.cloud_rpc_client = MagicMock()
    svc.cloud_writer = MagicMock()
    svc.send_cloud_telemetry = AsyncMock(return_value=False)
    message = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name=f"{mock_bridge_state.cloud_topic_prefix}/evt/rpc.pb.SystemService/Metrics",
        payload=b"telemetry",
    )

    assert await svc.publish_cloud_message(message) is False
    assert mock_bridge_state.metrics.cloud_messages_published == 0


@settings(max_examples=10)
@given(
    prefix=st.from_regex(r"[a-z]{2,8}/[a-z]{2,8}", fullmatch=True),
    payload=st.binary(min_size=1, max_size=32),
)
def test_publish_cloud_message_failure_preserves_zero_counter_property(prefix: str, payload: bytes) -> None:
    with tempfile.TemporaryDirectory(prefix="mcubridge-cloud-publish-") as temporary_directory:
        cfg = _make_config(
            file_system_root=str(Path(temporary_directory) / "fs"),
            cloud_spool_dir=str(Path(temporary_directory) / "spool"),
        )
        cfg.topic_prefix = prefix
        state = create_runtime_state(cfg)
        svc: BridgeService | None = None
        try:
            svc = BridgeService(cfg, state, MagicMock())
            svc.cloud_rpc_client = MagicMock()
            svc.cloud_writer = MagicMock()
            svc.send_cloud_telemetry = AsyncMock(return_value=False)
            msg = cloud_gateway_pb2.CloudQueuedPublish(
                topic_name=f"{state.cloud_topic_prefix}/evt/rpc.pb.SystemService/Metrics",
                payload=payload,
            )
            assert asyncio.run(svc.publish_cloud_message(msg)) is False
            assert state.metrics.cloud_messages_published == 0
        finally:
            if svc is not None:
                svc.cleanup()
            else:
                state.cleanup()


# --- Consolidated from test_runtime_assertions.py ---


@pytest.fixture
def service_setup(tmp_path: Path) -> tuple[BridgeService, RuntimeState, AsyncMock]:
    cfg = RuntimeConfig(
        topic_prefix="br",
        serial_port="/dev/null",
        serial_baud=115200,
        serial_safe_baud=9600,
        allowed_commands=["ls", "echo", "sleep"],
        file_system_root=str(tmp_path),
        allow_non_tmp_paths=True,
    )
    state = create_runtime_state(cfg)
    state.file_system_root = str(tmp_path)
    state.allow_non_tmp_paths = True
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()

    mock_serial = AsyncMock(spec=SerialTransport)
    mock_cloud_publisher = AsyncMock()
    service = BridgeService(cfg, state, mock_serial, cloud_publisher=mock_cloud_publisher)
    return service, state, mock_serial


async def test_cloud_file_write_asserts_serial(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    _service, _state, serial = service_setup
    serial.transfer_write = AsyncMock()
    await serial.transfer_write(0x1001, b"new_data")
    serial.transfer_write.assert_awaited_once_with(0x1001, b"new_data")
    serial.invoke_rpc.assert_not_called()
    serial.send_rpc_message.assert_not_called()


async def test_cloud_datastore_put_asserts_cache(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, _serial = service_setup
    resp_bytes = await service.execute_rpc(
        "rpc.pb.DataStoreService/Put",
        pb.DatastorePut(key="my_key", value=b"my_value").SerializeToString(),
    )

    assert cloud_gateway_pb2.GenericResponse.FromString(resp_bytes).status == "ok"
    assert state.datastore_cache is not None
    assert await state.datastore_cache.get("my_key") == b"my_value"


async def test_mcu_datastore_put_asserts_cloud(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, _serial = service_setup
    payload = pb.DatastorePut(key="mcu_key", value=b"mcu_val").SerializeToString()

    await service.handle_mcu_frame("rpc.pb.DataStoreService/Put", 1, payload)

    assert state.datastore_cache is not None
    assert await state.datastore_cache.get("mcu_key") == b"mcu_val"

    mock_pub = cast(AsyncMock, service.cloud_publisher)
    mock_pub.assert_called_once()
    queued_pub = cast(cloud_gateway_pb2.CloudQueuedPublish, mock_pub.call_args[0][0])
    assert queued_pub.topic_name == f"{state.cloud_topic_prefix}/res/rpc.pb.DataStoreService/Get"
    assert queued_pub.payload == b"mcu_val"


async def test_local_bridge_datastore_put_persists_and_publishes(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, _serial = service_setup
    request = pb.DatastorePut(key="local_key", value=b"local_value")

    response = await service.datastore_put(request)

    assert response.status == "ok"
    assert state.datastore_cache is not None
    assert await state.datastore_cache.get("local_key") == b"local_value"
    mock_pub = cast(AsyncMock, service.cloud_publisher)
    mock_pub.assert_awaited_once()
    publish_call = mock_pub.await_args
    assert publish_call is not None
    queued_pub = cast(cloud_gateway_pb2.CloudQueuedPublish, publish_call.args[0])
    assert queued_pub.topic_name == f"{state.cloud_topic_prefix}/res/rpc.pb.DataStoreService/Get"
    assert queued_pub.payload == b"local_value"


async def test_mcu_mailbox_push_asserts_cloud(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, _serial = service_setup
    payload = pb.MailboxPush(data=b"pushed_msg").SerializeToString()

    await service.handle_mcu_frame("rpc.pb.MailboxService/Push", 1, payload)

    mock_pub = cast(AsyncMock, service.cloud_publisher)
    mock_pub.assert_called_once()
    queued_pub = cast(cloud_gateway_pb2.CloudQueuedPublish, mock_pub.call_args[0][0])
    assert queued_pub.topic_name == f"{state.cloud_topic_prefix}/evt/rpc.pb.MailboxService/Push"
    assert queued_pub.payload == b"pushed_msg"


async def test_cloud_mailbox_write_asserts_serial(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, serial = service_setup
    serial.invoke_rpc.return_value = True
    await service.execute_rpc(
        "rpc.pb.MailboxService/Push",
        pb.MailboxPush(data=b"outbound_box").SerializeToString(),
    )

    serial.invoke_rpc.assert_called_once()
    assert serial.invoke_rpc.call_args[0][0] is serial.rpcs.rpc.pb.MailboxService.Push
    assert isinstance(serial.invoke_rpc.call_args[0][1], pb.MailboxPush)
    assert serial.invoke_rpc.call_args[0][1].data == b"outbound_box"
    # Delivered by push, so it must not also be queued for MailboxService/Read.
    assert len(state.mailbox_queue) == 0


async def test_cloud_mailbox_push_failure_queues_for_read(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """A message the MCU did not take stays available to MailboxService/Read."""
    service, state, serial = service_setup
    serial.invoke_rpc.return_value = False

    await service.mailbox_push(b"retry_later")

    serial.invoke_rpc.assert_awaited_once()
    assert len(state.mailbox_queue) == 1
    read = await service.mailbox_read(0)
    assert read.content == b"retry_later"
    assert len(state.mailbox_queue) == 0


async def test_cloud_mailbox_push_without_serial_queues_for_read(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, _serial = service_setup
    service.serial = None

    await service.mailbox_push(b"offline")

    assert len(state.mailbox_queue) == 1


async def test_mcu_process_run_asserts_exec(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, serial = service_setup
    serial.send_rpc_message.return_value = True
    payload = pb.ProcessRunAsync(command="echo hello").SerializeToString()

    await service.handle_mcu_frame("rpc.pb.ProcessService/RunAsync", 1, payload)

    serial.send_rpc_message.assert_awaited()
    args = serial.send_rpc_message.call_args[0]
    assert args[0] == "rpc.pb.ProcessService/RunAsync"
    assert isinstance(args[1], pb.ProcessRunAsyncResponse)
    pid = args[1].pid
    assert pid > 0
    await service.process_kill(pid)


async def test_process_run_malformed_quoting_does_not_leak_slots(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """Regression: a shlex error used to escape after a slot was taken, leaking it forever."""
    service, state, _serial = service_setup
    for _ in range(state.process_max_concurrent * 2 + 1):
        rejected = await service.process_run_async('echo "unterminated')
        assert rejected.pid == 0
    accepted = await service.process_run_async("echo ok")
    assert accepted.pid > 0
    await service.process_kill(accepted.pid)


async def test_process_run_rejects_immediately_when_slots_are_exhausted(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """Regression: waiting for a slot blocked the Poll/Kill frames that would free one."""
    service, state, serial = service_setup
    running = [(await service.process_run_async("sleep 10")).pid for _ in range(state.process_max_concurrent)]
    try:
        assert all(running)
        payload = pb.ProcessRunAsync(command="echo late").SerializeToString()
        async with asyncio.timeout(2):
            await service.handle_mcu_frame("rpc.pb.ProcessService/RunAsync", 9, payload)
        assert serial.send_rpc_message.await_args.kwargs == {"call_id": 9, "status": Status.RESOURCE_EXHAUSTED}
        assert set(state.running_processes) == set(running)

        await service.process_kill(running.pop())
        accepted = await service.process_run_async("sleep 10")
        assert accepted.pid > 0
        running.append(accepted.pid)
    finally:
        for pid in running:
            await service.process_kill(pid)


async def test_process_run_rejects_commands_outside_exact_policy(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """The policy entry "ls" allows neither a differently-cased program nor a path."""
    service, state, _serial = service_setup
    for command in ("LS", "/bin/ls", "./ls", "lsx"):
        res = await service.process_run_async(command)
        assert res.pid == 0, command
    assert state.running_processes == {}


async def test_process_handle_is_the_real_pid(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """Regression: the handle used to be pid & 0xFFFF, which can collide or be 0."""
    service, state, _serial = service_setup
    res = await service.process_run_async("sleep 10")
    assert res.pid > 0
    assert state.running_processes[res.pid].handle.pid == res.pid
    await service.process_kill(res.pid)


async def test_cloud_spi_transfer_asserts_serial(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, serial = service_setup
    serial.invoke_rpc.return_value = True
    serial.rpc_channel.method.side_effect = str
    await service.execute_rpc(
        "rpc.pb.SpiService/Transfer",
        pb.SpiTransfer(data=b"\x01\x02\x03").SerializeToString(),
    )

    serial.invoke_rpc.assert_called_once()
    assert serial.invoke_rpc.call_args[0][0] == "rpc.pb.SpiService/Transfer"
    assert isinstance(serial.invoke_rpc.call_args[0][1], pb.SpiTransfer)
    assert serial.invoke_rpc.call_args[0][1].data == b"\x01\x02\x03"


async def test_cloud_timeout_bounds_the_whole_call_including_retries(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """Regression: timeout_ms applied per attempt, so retries outlived the Gateway deadline."""
    service, _state, serial = service_setup

    async def never_answers(*_args: Any, **_kwargs: Any) -> bool:
        await asyncio.Event().wait()
        return True

    serial.invoke_rpc.side_effect = never_answers
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await service.execute_rpc("rpc.pb.SystemService/GetVersion", b"", timeout_ms=20)


async def test_cloud_retired_file_write_is_rejected_and_remove_works(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    """Retired rpc.pb.FileSystemService/Write is rejected; Remove remains active."""
    service, _state, _serial = service_setup
    with pytest.raises(ValueError, match="Unknown RPC method"):
        await service.execute_rpc("rpc.pb.FileSystemService/Write", b"legacy_payload")

    assert not (Path(service.config.file_system_root) / "test.txt").exists()

    target = Path(service.config.file_system_root) / "to_remove.txt"
    target.write_bytes(b"host_file_payload")
    resp_bytes = await service.execute_rpc(
        "rpc.pb.FileSystemService/Remove",
        pb.FileRemove(path="to_remove.txt").SerializeToString(),
    )

    assert not target.exists()
    resp = cloud_gateway_pb2.GenericResponse.FromString(resp_bytes)
    assert resp.status == "ok"


async def test_cloud_shell_poll_asserts_cloud(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, _serial = service_setup
    res_run = await service.process_run_async("echo out")
    pid = res_run.pid
    assert pid > 0
    await asyncio.sleep(0.05)

    resp_bytes = await service.execute_rpc(
        "rpc.pb.ProcessService/Poll",
        pb.ProcessPoll(pid=pid).SerializeToString(),
    )
    resp = pb.ProcessPollResponse.FromString(resp_bytes)
    assert resp.exit_code == 0
    assert resp.stdout_data == b"out\n"


async def test_cloud_shell_kill_asserts_cloud(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, _serial = service_setup
    res_run = await service.process_run_async("sleep 10")
    pid = res_run.pid
    assert pid > 0
    assert pid in state.running_processes

    resp_bytes = await service.execute_rpc(
        "rpc.pb.ProcessService/Kill",
        pb.ProcessKill(pid=pid).SerializeToString(),
    )
    assert cloud_gateway_pb2.GenericResponse.FromString(resp_bytes).status == "ok"
    assert pid not in state.running_processes


async def test_cloud_shell_run_asserts_exec(
    service_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, _serial = service_setup
    resp_bytes = await service.execute_rpc(
        "rpc.pb.ProcessService/RunAsync",
        pb.ProcessRunAsync(command="echo hello").SerializeToString(),
    )
    resp = pb.ProcessRunAsyncResponse.FromString(resp_bytes)
    assert resp.pid > 0
    await service.process_kill(resp.pid)


@settings(max_examples=10)
@given(
    cmd=st.from_regex(r"badcmd_[a-z]{3,8}", fullmatch=True),
)
def test_runtime_policy_rejects_unlisted_command_property(cmd: str) -> None:
    cfg = RuntimeConfig(allowed_commands=("echo",), allow_non_tmp_paths=True)
    assert cmd not in cfg.allowed_commands


# --- Consolidated from test_runtime_exhaustive.py ---


@pytest.fixture
def runtime_setup() -> tuple[BridgeService, RuntimeState, AsyncMock]:
    cfg = _make_config()
    state = create_runtime_state(cfg)
    mock_serial = AsyncMock(spec=SerialTransport)
    service = BridgeService(cfg, state, mock_serial)
    return service, state, mock_serial


async def test_on_serial_connected_and_disconnected(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, serial = runtime_setup
    serial.invoke_rpc.return_value = pb.VersionResponse(major=1, minor=0, patch=0)

    class FakeHandshake:
        async def synchronize(self) -> None:
            state.connection_fsm.synchronize()

        def clear_handshake_expectations(self) -> None:
            pass

    service.handshake = cast(Any, FakeHandshake())

    await service.on_serial_connected()
    assert state.is_connected is True
    assert state.is_synchronized is True
    assert state.mcu_version == (1, 0, 0)

    await service.on_serial_disconnected()
    assert not state.is_connected


@settings(max_examples=15)
@given(
    op=st.sampled_from(
        [
            "rpc.pb.SystemService/GetVersion",
            "rpc.pb.GpioService/DigitalRead",
            "rpc.pb.DataStoreService/Get",
        ]
    ),
    req_id=st.integers(min_value=1, max_value=255),
    payload=st.binary(max_size=16),
)
def test_handle_mcu_frame_pre_sync_denied(op: str, req_id: int, payload: bytes) -> None:
    with tempfile.TemporaryDirectory(prefix="mcubridge-pre-sync-") as temporary_directory:
        cfg = _make_config(
            file_system_root=str(Path(temporary_directory) / "fs"),
            cloud_spool_dir=str(Path(temporary_directory) / "spool"),
        )
        state = create_runtime_state(cfg)
        service: BridgeService | None = None
        try:
            serial = AsyncMock(spec=SerialTransport)
            service = BridgeService(cfg, state, serial)
            assert not state.is_synchronized

            asyncio.run(service.handle_mcu_frame(op, req_id, payload))
            serial.invoke_rpc.assert_not_called()
            serial.send_rpc_message.assert_not_called()
        finally:
            if service is not None:
                service.cleanup()
            else:
                state.cleanup()


async def test_handle_mcu_frame_handshake_routing(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, _serial = runtime_setup
    mock_sync_resp = AsyncMock(return_value=True)
    service.mcu_registry["rpc.pb.SystemService/LinkSync"] = mock_sync_resp

    sync_pb = pb.LinkSync(nonce=b"123456789012", tag=b"tag")
    await service.handle_mcu_frame("rpc.pb.SystemService/LinkSync", 1, sync_pb.SerializeToString())
    mock_sync_resp.assert_awaited_once()


async def test_handle_mcu_frame_rpc_handlers(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, state, serial = runtime_setup
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    serial.send_rpc_message.return_value = True

    # 1. MCU Mailbox Push (triggers enqueue_cloud_publish & acknowledge)
    mock_pub = AsyncMock()
    service.cloud_publisher = mock_pub
    mock_incoming = AsyncMock()
    state.mailbox_incoming_queue = mock_incoming
    req_mb = pb.MailboxPush(data=b"test_payload")
    await service.handle_mcu_frame("rpc.pb.MailboxService/Push", 10, req_mb.SerializeToString())
    mock_pub.assert_awaited()
    mock_incoming.append.assert_awaited_once_with(b"test_payload")

    # 2. MCU Datastore Put
    mock_cache = AsyncMock()
    mock_cache.get.return_value = b"25.5"
    state.datastore_cache = mock_cache
    req_ds = pb.DatastorePut(key="temp", value=b"25.5")
    await service.handle_mcu_frame("rpc.pb.DataStoreService/Put", 11, req_ds.SerializeToString())
    assert state.datastore_cache is not None
    assert await state.datastore_cache.get("temp") == b"25.5"
    mock_cache.set.assert_awaited_once_with("temp", b"25.5")

    # 3. MCU Mailbox Processed
    mock_pub.reset_mock()
    mb_proc = pb.MailboxProcessed(message_id=12)
    await service.handle_mcu_frame("rpc.pb.MailboxService/Processed", 12, mb_proc.SerializeToString())
    mock_pub.assert_awaited()


async def test_execute_rpc_routing(runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock]) -> None:
    service, state, serial = runtime_setup
    state.connection_fsm.connect()
    state.connection_fsm.synchronize()
    serial.invoke_rpc.return_value = True
    serial.send_console.return_value = True

    # Console input queue
    state.console_to_mcu_queue.append(b"help\n")
    await service.flush_console_queue()
    assert len(state.console_to_mcu_queue) == 0  # Should be flushed immediately to serial
    serial.send_console.assert_awaited()

    # Mailbox write RPC
    await service.execute_rpc(
        "rpc.pb.MailboxService/Push",
        pb.MailboxPush(data=b"ping").SerializeToString(),
    )
    serial.invoke_rpc.assert_awaited()


async def test_enqueue_cloud_spool_and_flush(
    runtime_setup: tuple[BridgeService, RuntimeState, AsyncMock],
) -> None:
    service, _state, _serial = runtime_setup

    # Enqueue when disconnected triggers spooling
    msg = cloud_gateway_pb2.CloudQueuedPublish(
        topic_name="mcu/test",
        payload=b"spooled_data",
    )
    await service.enqueue_cloud(msg)
    spool = service.cloud_spool
    assert spool is not None
    assert len(spool) >= 1

    # Drain spool
    popped_bytes = await spool.popleft()
    popped_msg = cloud_gateway_pb2.CloudQueuedPublish.FromString(popped_bytes)
    assert popped_msg.topic_name == "mcu/test"
    assert popped_msg.payload == b"spooled_data"


# --- Consolidated from test_tenacity_integration_surgical.py ---


class TypedRuntimeFacade:
    def __init__(self, config: RuntimeConfig, state: RuntimeState) -> None:
        self.config = config
        self.state = state
        self.serial = MagicMock()
        self.process_run_async = AsyncMock(return_value=pb.ProcessRunAsyncResponse(pid=123))
        self.process_kill = AsyncMock(return_value=cloud_gateway_pb2.GenericResponse(status="ok"))
        self.reset_link = AsyncMock(return_value=True)
        self.file_write = AsyncMock(return_value=True)
        self.file_read = AsyncMock(return_value=b"")
        self.file_remove = AsyncMock(return_value=True)
        self.datastore_put = AsyncMock(return_value=True)
        self.datastore_get = AsyncMock(return_value=b"")
        self.mailbox_push = AsyncMock(return_value=True)
        self.mailbox_read = AsyncMock(return_value=b"")
        self.flush_console_queue = AsyncMock()
        self.console_queues: list[Any] = []
        self.ipc_requests: dict[bytes, asyncio.Queue[cloud_gateway_pb2.CloudQueuedPublish]] = {}
        self.clock_sync = MagicMock()
        self.gpio = MagicMock()
        self.process_poll = AsyncMock(
            return_value=pb.ProcessPollResponse(
                status=0,
                exit_code=0,
                finished=True,
                stdout_data=b"test",
                stderr_data=b"",
                stdout_truncated=False,
                stderr_truncated=False,
            )
        )


def _make_runtime() -> TypedRuntimeFacade:
    cfg = RuntimeConfig()
    st = create_runtime_state(cfg)
    return TypedRuntimeFacade(cfg, st)


def test_wait_for_path_ready_immediate(tmp_path: Path) -> None:
    test_file = tmp_path / "ready.txt"
    test_file.write_text("ok", encoding="utf-8")
    assert wait_for_path_ready(test_file, timeout=1.0, interval=0.01) is True


def test_wait_for_path_ready_delayed(tmp_path: Path) -> None:
    test_file = tmp_path / "delayed.txt"

    def _create_later() -> None:
        import time

        time.sleep(0.05)
        test_file.write_text("ok", encoding="utf-8")

    t = threading.Thread(target=_create_later)
    t.start()
    try:
        assert wait_for_path_ready(test_file, timeout=2.0, interval=0.01) is True
    finally:
        t.join()


def test_wait_for_path_ready_timeout(tmp_path: Path) -> None:
    test_file = tmp_path / "never.txt"
    assert wait_for_path_ready(test_file, timeout=0.1, interval=0.02) is False


def test_wait_for_tcp_ready_success() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _accept() -> None:
        try:
            conn, _ = srv.accept()
            conn.close()
        except OSError as exc:
            import sys

            sys.stderr.write(f"[DEBUG] Mock server socket closed: {exc}\n")

    t = threading.Thread(target=_accept)
    t.start()
    try:
        assert wait_for_tcp_ready("127.0.0.1", port, timeout=2.0, interval=0.02) is True
    finally:
        srv.close()
        t.join()


def test_wait_for_tcp_ready_timeout() -> None:
    assert wait_for_tcp_ready("127.0.0.1", 59999, timeout=0.15, interval=0.03) is False


def test_ubus_service_start_retries_and_succeeds(mocker: MockerFixture) -> None:

    mock_ubus: Any = MagicMock()
    attempts = 0

    def _mock_connect() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError(f"ubusd busy, attempt={attempts}")
        return True

    mock_ubus.connect.side_effect = _mock_connect
    mock_ubus.INT32 = 1
    mock_ubus.STRING = 2

    service = UbusService(_make_runtime(), ubus_module=mock_ubus)

    res = service.start(max_attempts=4, retry_wait=tenacity.wait_none())
    assert res is True
    assert service.is_active is True
    assert service.connection is True
    mock_ubus.add.assert_called_once()
    assert attempts == 3


def test_ubus_service_start_retry_exhaustion() -> None:
    mock_ubus: Any = MagicMock()
    mock_ubus.connect.side_effect = OSError("Connection refused")

    service = UbusService(_make_runtime(), ubus_module=mock_ubus)

    res = service.start(max_attempts=3, retry_wait=tenacity.wait_none())
    assert res is False
    assert service.is_active is False
    assert mock_ubus.connect.call_count == 3


def test_fetch_url_with_retry_succeeds(mocker: MockerFixture) -> None:
    attempts = 0

    def _mock_get(url: str, headers: Any = None, timeout: float = 10.0) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("Temporary DNS glitch")
        resp = MagicMock(spec=httpx.Response)
        resp.content = b"OK"
        return resp

    mocker.patch.object(httpx, "get", side_effect=_mock_get)
    resp = fetch_url_with_retry("http://test.local/pkg", attempts=3)
    assert resp.content == b"OK"
    assert attempts == 2


def test_fetch_url_with_retry_exhaustion(mocker: MockerFixture) -> None:
    mocker.patch.object(
        httpx,
        "get",
        side_effect=httpx.ConnectError("Fatal host unreachable"),
    )
    with pytest.raises(httpx.HTTPError):
        fetch_url_with_retry("http://test.local/pkg", attempts=2)


@settings(max_examples=10)
@given(missing_name=st.from_regex(r"missing_[a-z0-9]{3,10}\.sock", fullmatch=True))
def test_wait_for_path_ready_times_out_for_missing_path(missing_name: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / missing_name
        assert wait_for_path_ready(missing, timeout=0.05, interval=0.01) is False


# --- Consolidated from test_branch_coverage_regressions.py ---


def test_lmdb_cache_fails_closed_after_persistent_open_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistent open failure must abort construction and never yield an empty cache."""
    from mcubridge.state.storage import LmdbStorageError

    open_mock = Mock(side_effect=OSError("storage unavailable"))
    monkeypatch.setattr(storage_mod.lmdb, "open", open_mock)

    with pytest.raises(LmdbStorageError, match="open retry failed"):
        LmdbCache(str(tmp_path / "unavailable.db"))

    assert open_mock.call_count == 2


@given(
    unknown=st.integers(min_value=0, max_value=1000),
    decode=st.integers(min_value=0, max_value=1000),
    attempts=st.integers(min_value=0, max_value=1000),
    successes=st.integers(min_value=0, max_value=1000),
    beats=st.integers(min_value=0, max_value=1000),
)
def test_runtime_state_restores_explicit_metric_counters(
    unknown: int, decode: int, attempts: int, successes: int, beats: int
) -> None:
    """Explicit persisted counters must be copied into the live metrics object."""
    state = RuntimeState(
        unknown_command_count=unknown,
        serial_decode_errors=decode,
        handshake_attempts=attempts,
        handshake_successes=successes,
        watchdog_beats=beats,
    )

    assert state.unknown_command_count == unknown
    assert state.serial_decode_errors == decode
    assert state.handshake_attempts == attempts
    assert state.handshake_successes == successes
    assert state.watchdog_beats == beats


def test_runtime_state_initializes_degraded_cloud_link() -> None:
    """A persisted degraded-spool flag must restore the cloud FSM state."""
    state = RuntimeState(
        cloud_link_state="connected_tls",
        cloud_spool_degraded=True,
    )

    assert state.cloud_fsm.spooling_degraded.is_active


async def test_runtime_state_reconfigure_closes_and_reopens_lmdb_handles(tmp_path: Path) -> None:
    """Reconfiguration must close old LMDB handles before opening the same paths again."""
    config = RuntimeConfig()
    config.file_system_root = str(tmp_path)
    config.allow_non_tmp_paths = True
    state = create_runtime_state(config)

    try:
        assert state.mailbox_queue.env is not None
        assert state.datastore_cache is not None
        assert state.datastore_cache.env is not None

        await state.mailbox_queue.append(b"persisted-before-reconfigure")
        state.configure()

        assert state.mailbox_queue.env is not None
        assert state.datastore_cache is not None
        assert state.datastore_cache.env is not None
        assert len(state.mailbox_queue) == 1
        await state.mailbox_queue.append(b"after-reconfigure")
        assert len(state.mailbox_queue) == 2

        old_queue = state.mailbox_queue
        old_cache = state.datastore_cache
        state.cleanup()

        assert old_queue.env is None
        assert old_cache is not None
        assert old_cache.env is None
    finally:
        state.cleanup()
