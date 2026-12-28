"""Runtime state container for the MCU Bridge daemon."""

from __future__ import annotations

import asyncio
import collections
import math
import time
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

import lmdb
import psutil
import structlog
from google.protobuf.json_format import ParseDict
from statemachine import State, StateMachine

from ..config.settings import RuntimeConfig
from ..protocol import cloud_gateway_pb2, config_schema_pb2, mcu_wire_pb2
from ..protocol import protocol
from ..protocol.protocol import (
    DEFAULT_CLOUD_QUEUE_LIMIT,
    DEFAULT_FILE_STORAGE_QUOTA_BYTES,
    DEFAULT_FILE_SYSTEM_ROOT,
    DEFAULT_FILE_WRITE_MAX_BYTES,
    DEFAULT_MAILBOX_QUEUE_LIMIT,
    DEFAULT_PROCESS_MAX_CONCURRENT,
    DEFAULT_PROCESS_TIMEOUT,
    DEFAULT_SERIAL_RESPONSE_TIMEOUT,
    DEFAULT_WATCHDOG_INTERVAL,
)
from ..protocol.structures import (
    create_allowed_policy,
)
from ..security.security import LinkCipher
from .metrics import DaemonMetrics
from .storage import LmdbCache, LmdbDeque, LmdbStorageUnavailableError

logger = structlog.get_logger("mcubridge.state")


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """Truncate UTF-8 text at a code-point boundary without suppressing decode errors."""
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    truncated = encoded[:max_bytes]
    while truncated:
        try:
            return truncated.decode("utf-8")
        except UnicodeDecodeError as exc:
            truncated = truncated[: exc.start]
    return ""


def terminate_pid_tree(pid: int, timeout: float = float(protocol.PROCESS_KILL_TIMEOUT_SECONDS)) -> None:
    """Recursively terminate an arbitrary process tree by root PID. [SIL-2]"""
    if pid <= 0 or not psutil.pid_exists(pid):
        return
    try:
        p = psutil.Process(pid)
        procs = p.children(recursive=True) + [p]
        for proc in procs:
            proc.terminate()
        _, alive = psutil.wait_procs(procs, timeout=timeout)
        for lingering in alive:
            lingering.kill()
    except (psutil.NoSuchProcess, ProcessLookupError, psutil.AccessDenied) as exc:
        logger.debug("Process termination skipped; process already dead or inaccessible", pid=pid, error=str(exc))
        return


def _make_cloud_publish_queue(maxsize: int = 0) -> asyncio.Queue[cloud_gateway_pb2.CloudQueuedPublish]:
    normalized = max(0, maxsize)
    return asyncio.Queue[cloud_gateway_pb2.CloudQueuedPublish](maxsize=normalized)


class ProcessState(StrEnum):
    """[SIL-2] Deterministic lifecycle states for spawned subprocesses."""

    SPAWNING = "spawning"
    RUNNING = "running"
    TERMINATING = "terminating"
    EXITED = "exited"


class ProcessMachine(StateMachine):
    """[SIL-2] Deterministic lifecycle state machine for asynchronous subprocesses."""

    allow_event_without_transition = True

    spawning = State(value="spawning", initial=True)
    running = State(value="running")
    terminating = State(value="terminating")
    exited = State(value="exited", final=True)

    start = spawning.to(running)
    terminate = running.to(terminating) | terminating.to(terminating)
    finish = running.to(exited) | terminating.to(exited) | spawning.to(exited)


class ProcessContext:
    __slots__ = ("handle", "io_lock", "exit_code", "status", "fsm")
    handle: asyncio.subprocess.Process

    def __init__(self, handle: asyncio.subprocess.Process) -> None:
        self.handle = handle
        self.io_lock = asyncio.Lock()
        self.exit_code = 0
        self.status = ProcessState.RUNNING.value
        self.fsm = ProcessMachine(model=self, state_field="status", start_value=self.status)


class SerialLinkMachine(StateMachine):
    """[SIL-2] Strongly-typed deterministic FSM for serial link connection and physical flow control."""

    allow_event_without_transition = True

    disconnected = State(value="disconnected", initial=True)
    opening = State(value="opening")
    negotiating_baud = State(value="negotiating_baud")
    connected = State(value="connected")
    synchronized = State(value="synchronized")
    paused = State(value="paused")
    fault = State(value="fault")

    open_port = disconnected.to(opening) | opening.to(opening) | fault.to(opening)
    start_negotiating = (
        opening.to(negotiating_baud)
        | disconnected.to(negotiating_baud)
        | connected.to(negotiating_baud)
        | synchronized.to(negotiating_baud)
        | negotiating_baud.to(negotiating_baud)
    )
    connect = (
        disconnected.to(connected)
        | opening.to(connected)
        | negotiating_baud.to(connected)
        | synchronized.to(connected)
        | paused.to(connected)
        | fault.to(connected)
        | connected.to(connected)
    )
    synchronize = (
        disconnected.to(synchronized)
        | opening.to(synchronized)
        | negotiating_baud.to(synchronized)
        | connected.to(synchronized)
        | paused.to(synchronized)
        | fault.to(synchronized)
        | synchronized.to(synchronized)
    )
    pause = synchronized.to(paused) | connected.to(paused) | paused.to(paused)
    resume = paused.to(synchronized) | synchronized.to(synchronized) | paused.to(connected) | connected.to(connected)
    fail = (
        disconnected.to(fault)
        | opening.to(fault)
        | negotiating_baud.to(fault)
        | connected.to(fault)
        | synchronized.to(fault)
        | paused.to(fault)
        | fault.to(fault)
    )
    disconnect = (
        connected.to(disconnected)
        | synchronized.to(disconnected)
        | opening.to(disconnected)
        | negotiating_baud.to(disconnected)
        | paused.to(disconnected)
        | fault.to(disconnected)
        | disconnected.to(disconnected)
    )


class DaemonLifecycleMachine(StateMachine):
    """[SIL-2] Deterministic lifecycle FSM for BridgeService daemon."""

    allow_event_without_transition = True

    uninitialized = State(value="uninitialized", initial=True)
    starting = State(value="starting")
    running = State(value="running")
    draining = State(value="draining")
    stopped = State(value="stopped")

    start = uninitialized.to(starting) | stopped.to(starting)
    run = starting.to(running) | running.to(running)
    drain = running.to(draining) | starting.to(draining) | draining.to(draining)
    stop = (
        draining.to(stopped)
        | running.to(stopped)
        | starting.to(stopped)
        | uninitialized.to(stopped)
        | stopped.to(stopped)
    )


class CloudLinkState(StrEnum):
    """[SIL-2] Discrete states for client Cloud Gateway link."""

    DISABLED = "disabled"
    CONNECTING = "connecting"
    CONNECTED_TLS = "connected_tls"
    SPOOLING_DEGRADED = "spooling_degraded"
    RECONNECTING = "reconnecting"


class CloudLinkMachine(StateMachine):
    """[SIL-2] Strongly-typed deterministic FSM for client Cloud Gateway link."""

    allow_event_without_transition = True

    disabled = State(value="disabled", initial=True)
    connecting = State(value="connecting")
    connected_tls = State(value="connected_tls")
    spooling_degraded = State(value="spooling_degraded")
    reconnecting = State(value="reconnecting")

    start_connecting = (
        disabled.to(connecting)
        | reconnecting.to(connecting)
        | spooling_degraded.to(connecting)
        | connecting.to(connecting)
    )
    connect_tls = (
        connecting.to(connected_tls)
        | reconnecting.to(connected_tls)
        | spooling_degraded.to(connected_tls)
        | connected_tls.to(connected_tls)
    )
    degrade = (
        connected_tls.to(spooling_degraded)
        | connecting.to(spooling_degraded)
        | reconnecting.to(spooling_degraded)
        | spooling_degraded.to(spooling_degraded)
    )
    start_reconnect = spooling_degraded.to(reconnecting) | connecting.to(reconnecting) | reconnecting.to(reconnecting)
    disable = (
        connecting.to(disabled)
        | connected_tls.to(disabled)
        | spooling_degraded.to(disabled)
        | reconnecting.to(disabled)
        | disabled.to(disabled)
    )


class RuntimeState:
    """Aggregated mutable state shared across the daemon layers. [SIL-2]"""

    def __init__(self, **kwargs: Any) -> None:
        self.metrics: DaemonMetrics = kwargs.get("metrics") or DaemonMetrics()
        self.mcu_pigweed_metrics: dict[str, Any] = kwargs.get("mcu_pigweed_metrics") or {}
        self.mcu_pigweed_metrics_status: str = kwargs.get("mcu_pigweed_metrics_status", "not_sampled")
        self.serial_writer: Any | None = kwargs.get("serial_writer")
        self.state: str = kwargs.get("state", "disconnected")

        self.cloud_queue_limit: int = kwargs.get("cloud_queue_limit", DEFAULT_CLOUD_QUEUE_LIMIT)
        self.cloud_publish_queue: asyncio.Queue[cloud_gateway_pb2.CloudQueuedPublish] = kwargs.get(
            "cloud_publish_queue"
        ) or _make_cloud_publish_queue(self.cloud_queue_limit)
        self.cloud_drop_counts: dict[str, int] = kwargs.get("cloud_drop_counts") or {}
        self.allow_non_tmp_paths: bool = kwargs.get("allow_non_tmp_paths", False)
        self.datastore_cache: LmdbCache | None = kwargs.get("datastore_cache")

        self.mailbox_queue: LmdbDeque = kwargs.get("mailbox_queue") or LmdbDeque(path=":memory:")
        self.mailbox_incoming_queue: LmdbDeque = kwargs.get("mailbox_incoming_queue") or LmdbDeque(path=":memory:")

        self.serial_tx_allowed: asyncio.Event = kwargs.get("serial_tx_allowed") or asyncio.Event()
        self.console_to_mcu_queue: collections.deque[bytes] = kwargs.get("console_to_mcu_queue") or collections.deque()

        self.running_processes: dict[int, ProcessContext] = kwargs.get("running_processes") or {}
        self.process_lock: asyncio.Lock = kwargs.get("process_lock") or asyncio.Lock()
        self.allowed_policy: config_schema_pb2.AllowedCommandPolicy = kwargs.get(
            "allowed_policy"
        ) or create_allowed_policy([])
        self.topic_authorization: config_schema_pb2.TopicAuthorization | None = kwargs.get("topic_authorization")
        self.process_timeout: int = kwargs.get("process_timeout", DEFAULT_PROCESS_TIMEOUT)
        self.file_system_root: str = kwargs.get("file_system_root", DEFAULT_FILE_SYSTEM_ROOT)
        self.file_write_max_bytes: int = kwargs.get("file_write_max_bytes", DEFAULT_FILE_WRITE_MAX_BYTES)
        self.file_storage_quota_bytes: int = kwargs.get("file_storage_quota_bytes", DEFAULT_FILE_STORAGE_QUOTA_BYTES)
        self.file_storage_bytes_used: int = kwargs.get("file_storage_bytes_used", 0)
        self.file_write_limit_rejections: int = kwargs.get("file_write_limit_rejections", 0)
        self.file_storage_limit_rejections: int = kwargs.get("file_storage_limit_rejections", 0)
        self.cloud_topic_prefix: str = kwargs.get("cloud_topic_prefix", protocol.CLOUD_DEFAULT_TOPIC_PREFIX)
        self.watchdog_enabled: bool = kwargs.get("watchdog_enabled", False)
        self.watchdog_interval: float = kwargs.get("watchdog_interval", DEFAULT_WATCHDOG_INTERVAL)
        self.last_watchdog_beat: float = kwargs.get("last_watchdog_beat", 0.0)

        self.mailbox_queue_limit: int = kwargs.get("mailbox_queue_limit", DEFAULT_MAILBOX_QUEUE_LIMIT)

        self.mcu_version: tuple[int, int, int] | None = kwargs.get("mcu_version")
        self._mcu_capabilities: mcu_wire_pb2.Capabilities | None = None
        self.mcu_capabilities = kwargs.get("mcu_capabilities")
        self.link_handshake_nonce: bytes | None = kwargs.get("link_handshake_nonce")
        self.link_sync_event: asyncio.Event = kwargs.get("link_sync_event") or asyncio.Event()
        self.link_cipher: LinkCipher | None = kwargs.get("link_cipher")
        self.link_nonce_length: int = kwargs.get("link_nonce_length", 0)
        self.handshake_failure_streak: int = kwargs.get("handshake_failure_streak", 0)
        self.handshake_backoff_until: float = kwargs.get("handshake_backoff_until", 0.0)
        self.handshake_rate_until: float = kwargs.get("handshake_rate_until", 0.0)
        self.last_handshake_error: str | None = kwargs.get("last_handshake_error")
        self.last_handshake_unix: float = kwargs.get("last_handshake_unix", 0.0)
        self.handshake_last_duration: float = kwargs.get("handshake_last_duration", 0.0)
        self.handshake_fatal_count: int = kwargs.get("handshake_fatal_count", 0)
        self.handshake_fatal_reason: str | None = kwargs.get("handshake_fatal_reason")
        self.handshake_fatal_detail: str | None = kwargs.get("handshake_fatal_detail")
        self.handshake_fatal_unix: float = kwargs.get("handshake_fatal_unix", 0.0)
        self.handshake_last_started: float = kwargs.get("handshake_last_started", 0.0)
        self.process_max_concurrent: int = kwargs.get("process_max_concurrent", DEFAULT_PROCESS_MAX_CONCURRENT)
        self.unknown_command_last_id: int = kwargs.get("unknown_command_last_id", 0)
        self.config_source: str = kwargs.get("config_source", "uci")
        self.serial_response_timeout_ms: int = kwargs.get(
            "serial_response_timeout_ms", int(DEFAULT_SERIAL_RESPONSE_TIMEOUT * 1000)
        )
        self.supervisor_stats: dict[str, mcu_wire_pb2.SupervisorSnapshot] = kwargs.get("supervisor_stats") or {}

        self.cloud_dropped_messages: int = kwargs.get("cloud_dropped_messages", 0)
        self.unknown_command_count: int = int(kwargs.get("unknown_command_count", 0))
        self.serial_decode_errors: int = int(kwargs.get("serial_decode_errors", 0))
        self.handshake_attempts: int = int(kwargs.get("handshake_attempts", 0))
        self.handshake_successes: int = int(kwargs.get("handshake_successes", 0))
        self.watchdog_beats: int = int(kwargs.get("watchdog_beats", 0))

        self.cloud_spool_corrupt_dropped: int = kwargs.get("cloud_spool_corrupt_dropped", 0)
        self.cloud_spool_dropped_limit: int = kwargs.get("cloud_spool_dropped_limit", 0)
        self.cloud_spool_trim_events: int = kwargs.get("cloud_spool_trim_events", 0)
        self.cloud_spool_last_trim_unix: float = kwargs.get("cloud_spool_last_trim_unix", 0.0)
        self.cloud_spool_failure_reason: str | None = kwargs.get("cloud_spool_failure_reason")
        self.cloud_spool_pending_messages: int = kwargs.get("cloud_spool_pending_messages", 0)
        self.clock_offset_us: int = kwargs.get("clock_offset_us", 0)
        self.clock_rtt_us: int = kwargs.get("clock_rtt_us", 0)
        self.clock_sync_count: int = kwargs.get("clock_sync_count", 0)
        self.clock_last_sync_timestamp: float = kwargs.get("clock_last_sync_timestamp", 0.0)
        self.clock_last_host_time_us: int = kwargs.get("clock_last_host_time_us", 0)
        self.pin_subscriptions: dict[int, dict[str, Any]] = kwargs.get("pin_subscriptions") or {}
        self.pin_events_count: int = kwargs.get("pin_events_count", 0)
        self.connection_fsm: SerialLinkMachine = SerialLinkMachine(
            model=self,
            state_field="state",
            start_value=self.state,
            listeners=[self],
        )
        self.cloud_link_state: str = kwargs.get("cloud_link_state", CloudLinkState.DISABLED.value)
        self.cloud_fsm: CloudLinkMachine = CloudLinkMachine(
            model=self,
            state_field="cloud_link_state",
            start_value=self.cloud_link_state,
            listeners=[self],
        )
        self._cloud_spool_degraded: bool = bool(kwargs.get("cloud_spool_degraded", False))
        if kwargs.get("mcu_is_paused", False):
            self.connection_fsm.pause()
        if kwargs.get("cloud_spool_degraded", False):
            self.cloud_fsm.degrade()

    @property
    def mcu_version_str(self) -> str:
        return ".".join(map(str, self.mcu_version)) if self.mcu_version is not None else "unknown"

    @property
    def mcu_capabilities(self) -> mcu_wire_pb2.Capabilities | None:
        return self._mcu_capabilities

    @mcu_capabilities.setter
    def mcu_capabilities(self, value: mcu_wire_pb2.Capabilities | dict[str, Any] | None) -> None:
        if value is None or isinstance(value, mcu_wire_pb2.Capabilities):
            self._mcu_capabilities = value
        else:
            caps = mcu_wire_pb2.Capabilities()
            ParseDict(value, cast(Any, caps), ignore_unknown_fields=True)
            self._mcu_capabilities = caps

    @property
    def clock_status_dict(self) -> dict[str, Any]:
        return {
            "offset_us": self.clock_offset_us,
            "rtt_us": self.clock_rtt_us,
            "sync_count": self.clock_sync_count,
            "last_sync_unix": self.clock_last_sync_timestamp,
        }

    @property
    def mcu_status_counts(self) -> dict[str, int]:
        return dict(self.metrics.mcu_status_counts.items())

    @property
    def topic_prefix(self) -> str:
        return self.cloud_topic_prefix

    @property
    def is_connected(self) -> bool:
        return (
            self.connection_fsm.connected.is_active
            or self.connection_fsm.synchronized.is_active
            or self.connection_fsm.paused.is_active
        )

    @property
    def is_synchronized(self) -> bool:
        return self.connection_fsm.synchronized.is_active or self.connection_fsm.paused.is_active

    @property
    def mcu_is_paused(self) -> bool:
        return self.connection_fsm.paused.is_active

    @mcu_is_paused.setter
    def mcu_is_paused(self, value: bool) -> None:
        if value:
            if not self.connection_fsm.paused.is_active:
                self.connection_fsm.pause()
        else:
            if self.connection_fsm.paused.is_active:
                self.connection_fsm.resume()

    @property
    def cloud_spool_degraded(self) -> bool:
        return self._cloud_spool_degraded or self.cloud_fsm.spooling_degraded.is_active

    @cloud_spool_degraded.setter
    def cloud_spool_degraded(self, value: bool) -> None:
        self._cloud_spool_degraded = value
        if value:
            if not self.cloud_fsm.spooling_degraded.is_active and not self.cloud_fsm.disabled.is_active:
                self.cloud_fsm.degrade()
        else:
            if self.cloud_fsm.spooling_degraded.is_active:
                self.cloud_fsm.connect_tls()

    def _set_event(self, attr: str, active: bool) -> None:
        if (ev := getattr(self, attr, None)) is not None:
            ev.set() if active else ev.clear()

    def _apply_link_state(
        self, link_state: str | None = None, *, sync: bool | None = None, tx: bool | None = None
    ) -> None:
        if link_state is not None:
            self.metrics.link_state = link_state
        if sync is not None:
            self._set_event("link_sync_event", sync)
        if tx is not None:
            self._set_event("serial_tx_allowed", tx)

    def on_enter_connected(self) -> None:
        self._apply_link_state("connected", tx=True)

    def on_enter_disconnected(self) -> None:
        self._apply_link_state("disconnected", sync=False)

    def on_enter_synchronized(self) -> None:
        self._apply_link_state("synchronized", sync=True, tx=True)

    def on_enter_paused(self) -> None:
        self._apply_link_state(tx=False)

    def on_enter_fault(self) -> None:
        self._apply_link_state("disconnected", sync=False, tx=False)

    def on_enter_negotiating_baud(self) -> None:
        self._apply_link_state(tx=False)

    def on_enter_connected_tls(self) -> None:
        self._cloud_spool_degraded = False

    def on_enter_spooling_degraded(self) -> None:
        self._cloud_spool_degraded = True

    @property
    def handshake_failures(self) -> int:
        """Total handshake failures (Calculated)."""
        return max(0, self.handshake_attempts - self.handshake_successes)

    @property
    def fatal_count(self) -> int:
        """Total fatal handshake / link reset failures."""
        return self.handshake_fatal_count

    @fatal_count.setter
    def fatal_count(self, value: int) -> None:
        self.handshake_fatal_count = value

    @property
    def allowed_commands(self) -> tuple[str, ...]:
        """Return the current allowed command list from policy."""
        return tuple(self.allowed_policy.entries)

    def get_storage_subdir(self, subdir: str) -> Path | None:
        """Resolve, validate, and create a managed storage directory under file_system_root. [SIL-2]"""
        if self.file_system_root and (
            self.allow_non_tmp_paths
            or protocol.path_within_roots(
                self.file_system_root, protocol.VOLATILE_STORAGE_PATHS | protocol.PERSISTENT_STORAGE_PATHS
            )
        ):
            directory = Path(self.file_system_root) / subdir
            try:
                directory.mkdir(parents=True, exist_ok=True)
                return directory
            except (OSError, RuntimeError) as exc:
                logger.warning("Storage directory creation failed", subdir=subdir, error=str(exc))
        return None

    @staticmethod
    def _close_storage_resource(resource: Any) -> None:
        """Close a storage resource synchronously before replacing its LMDB handle."""
        if resource is None:
            return
        # Inspect the resource type rather than the instance: mocks may
        # synthesize attributes such as close_sync, and tests may patch the
        # module-level LMDB classes with factories.
        resource_type = cast(type[Any], type(resource))
        close_sync = getattr(resource_type, "close_sync", None)
        if callable(close_sync):
            resource.close_sync()
            return
        close = getattr(resource, "close", None)
        if callable(close):
            result = close()
            if asyncio.iscoroutine(result):
                result.close()

    def configure(self) -> None:
        def _safe_close(resource: Any) -> None:
            try:
                self._close_storage_resource(resource)
            except (lmdb.Error, OSError, RuntimeError, AttributeError) as e:
                logger.debug("Resource closure notice during reconfiguration", error=e)

        _safe_close(self.mailbox_queue)
        _safe_close(self.mailbox_incoming_queue)
        _safe_close(self.datastore_cache)

        # An absent root explicitly selects volatile-only operation. A
        # configured persistent root must never silently fall back to RAM.
        self.datastore_cache = None
        self.cloud_publish_queue = _make_cloud_publish_queue(self.cloud_queue_limit)
        self.console_to_mcu_queue = collections.deque[bytes](maxlen=self.mailbox_queue_limit)
        if not self.file_system_root:
            self.mailbox_queue = LmdbDeque(path=":memory:", maxlen=self.mailbox_queue_limit)
            self.mailbox_incoming_queue = LmdbDeque(path=":memory:", maxlen=self.mailbox_queue_limit)
            return

        created: list[Any] = []

        def _storage_directory(subdir: str) -> Path:
            directory = self.get_storage_subdir(subdir)
            if directory is None:
                raise LmdbStorageUnavailableError(
                    f"Configured persistent storage directory is unavailable: {self.file_system_root}/{subdir}"
                )
            return directory

        try:
            mailbox_out = LmdbDeque(
                path=str(_storage_directory("mailbox_out") / "spool_lmdb"),
                maxlen=self.mailbox_queue_limit,
            )
            created.append(mailbox_out)
            mailbox_in = LmdbDeque(
                path=str(_storage_directory("mailbox_in") / "spool_lmdb"),
                maxlen=self.mailbox_queue_limit,
            )
            created.append(mailbox_in)
            datastore = LmdbCache(str(_storage_directory("datastore") / "data_lmdb"))
            created.append(datastore)
        except Exception:
            for resource in reversed(created):
                try:
                    self._close_storage_resource(resource)
                except (lmdb.Error, OSError, RuntimeError, AttributeError) as close_error:
                    logger.error(
                        "Failed to close partially initialized persistent storage",
                        error=str(close_error),
                    )
            raise

        self.mailbox_queue = mailbox_out
        self.mailbox_incoming_queue = mailbox_in
        self.datastore_cache = datastore

    def build_metrics_snapshot(self) -> mcu_wire_pb2.DaemonMetrics:
        """Build a concrete metrics snapshot for telemetry. [SIL-2]"""
        supervisors = [
            mcu_wire_pb2.SupervisorEntry(name=name, stats=stats) for name, stats in self.supervisor_stats.items()
        ]
        cloud_drop_counts = [
            mcu_wire_pb2.CloudDropCount(topic=topic, count=count) for topic, count in self.cloud_drop_counts.items()
        ]
        retries = [
            mcu_wire_pb2.ComponentRetry(component=component, count=count)
            for component, count in self.metrics.retries.items()
        ]
        mcu_status_counts = [
            mcu_wire_pb2.McuStatusCount(status=status, count=count)
            for status, count in self.metrics.mcu_status_counts.items()
        ]
        pigweed_metric_samples: list[mcu_wire_pb2.PigweedMetricSample] = []
        metric_items = sorted(self.mcu_pigweed_metrics.items())
        metrics_truncated = len(metric_items) > 32
        for raw_path, value in metric_items[:32]:
            metric_path = _truncate_utf8(raw_path, 96)
            if not metric_path:
                continue
            if isinstance(value, bool):
                sample = mcu_wire_pb2.PigweedMetricSample(path=metric_path, bool_value=value)
            elif isinstance(value, int) and -(1 << 63) <= value < (1 << 63):
                sample = mcu_wire_pb2.PigweedMetricSample(path=metric_path, int_value=value)
            elif isinstance(value, float) and math.isfinite(value):
                sample = mcu_wire_pb2.PigweedMetricSample(path=metric_path, float_value=value)
            elif isinstance(value, str):
                text_value = _truncate_utf8(value, 64)
                sample = mcu_wire_pb2.PigweedMetricSample(path=metric_path, text_value=text_value)
            else:
                continue
            pigweed_metric_samples.append(sample)
        metric_status = self.mcu_pigweed_metrics_status
        if metrics_truncated and metric_status == "ok":
            metric_status = "truncated"
        try:
            uptime = max(0.0, time.time() - psutil.boot_time())
        except (AttributeError, OSError) as exc:
            logger.debug("Failed to read system boot time for uptime metric", error=str(exc))
            uptime = self.metrics.uptime_seconds

        return mcu_wire_pb2.DaemonMetrics(
            cloud_queue_depth=self.cloud_publish_queue.qsize(),
            cloud_dropped_messages=self.cloud_dropped_messages,
            cloud_drop_counts=cloud_drop_counts,
            cloud_spool_corrupt_dropped=self.cloud_spool_corrupt_dropped,
            cloud_spool_dropped_limit=self.cloud_spool_dropped_limit,
            cloud_spool_trim_events=self.cloud_spool_trim_events,
            cloud_spool_last_trim_unix=self.cloud_spool_last_trim_unix,
            cloud_spool_degraded=self.cloud_spool_degraded,
            cloud_spool_failure_reason=self.cloud_spool_failure_reason or "",
            cloud_spool_pending_messages=self.cloud_spool_pending_messages,
            queue_depths=mcu_wire_pb2.QueueDepths(
                cloud_publish=self.cloud_publish_queue.qsize(),
                console=len(self.console_to_mcu_queue),
                mailbox_outgoing=len(self.mailbox_queue),
                mailbox_incoming=len(self.mailbox_incoming_queue),
                running_processes=len(self.running_processes),
            ),
            link_synchronised=self.is_synchronized,
            unknown_command_count=self.unknown_command_count,
            unknown_command_last_id=self.unknown_command_last_id,
            supervisors=supervisors,
            heartbeat_unix=time.time(),
            watchdog_enabled=self.watchdog_enabled,
            watchdog_interval=self.watchdog_interval,
            serial_bytes_sent=self.metrics.serial_bytes_sent,
            serial_bytes_received=self.metrics.serial_bytes_received,
            serial_frames_sent=self.metrics.serial_frames_sent,
            serial_frames_received=self.metrics.serial_frames_received,
            serial_retries=self.metrics.serial_retries,
            serial_failures=self.metrics.serial_failures,
            serial_crc_errors=self.metrics.serial_crc_errors,
            serial_decode_errors=self.serial_decode_errors,
            serial_latency_ms=self.metrics.serial_latency_ms,
            rpc_latency_ms=self.metrics.rpc_latency_ms,
            handshake_attempts=self.handshake_attempts,
            handshake_successes=self.handshake_successes,
            handshake_state=self.metrics.handshake_state,
            link_state=self.metrics.link_state,
            watchdog_beats=self.watchdog_beats,
            uptime_seconds=uptime,
            cloud_messages_published=self.metrics.cloud_messages_published,
            retries=retries,
            mcu_status_counts=mcu_status_counts,
            mcu_pigweed_metrics=pigweed_metric_samples,
            mcu_pigweed_metrics_status=metric_status,
            pw_transfer_reads=self.metrics.pw_transfer_reads,
            pw_transfer_writes=self.metrics.pw_transfer_writes,
            pw_transfer_bytes_read=self.metrics.pw_transfer_bytes_read,
            pw_transfer_bytes_written=self.metrics.pw_transfer_bytes_written,
            pw_transfer_failures=self.metrics.pw_transfer_failures,
            pw_transfer_aborts=self.metrics.pw_transfer_aborts,
            pw_transfer_duration_ms=self.metrics.pw_transfer_duration_ms,
            pw_log_frames_received=self.metrics.pw_log_frames_received,
            pw_log_detokenize_failures=self.metrics.pw_log_detokenize_failures,
        )

    def build_system_status_snapshot(self) -> cloud_gateway_pb2.SystemStatus:
        """Sample host OS CPU, memory, load average, and uptime into a typed SystemStatus."""
        try:
            sys_cpu = psutil.cpu_percent(interval=None)
            vmem = psutil.virtual_memory()
            total_mem = vmem.total
            avail_mem = vmem.available
            load1m = psutil.getloadavg()[0]
            uptime = max(0.0, time.time() - psutil.boot_time())
        except (OSError, RuntimeError, AttributeError, IndexError, ValueError) as exc:
            logger.debug("Failed to sample system telemetry metrics", error=str(exc))
            sys_cpu = 0.0
            total_mem = 0
            avail_mem = 0
            load1m = 0.0
            uptime = 0.0

        return cloud_gateway_pb2.SystemStatus(
            cpu_percent=sys_cpu,
            memory_total_bytes=total_mem,
            memory_available_bytes=avail_mem,
            load_avg_1m=load1m,
            uptime_seconds=uptime,
        )

    def build_status_snapshot(self) -> cloud_gateway_pb2.BridgeStatus:
        """Build a holistic snapshot of the bridge status. [SIL-2]"""
        system_pb = self.build_system_status_snapshot()

        proc_stats: list[cloud_gateway_pb2.ProcessStats] = []
        try:
            curr_p = psutil.Process()
            with curr_p.oneshot():
                curr_mem = curr_p.memory_info().rss
                curr_cpu = curr_p.cpu_percent(interval=None)
                proc_name = curr_p.name() or "mcubridge-daemon"
            proc_stats.append(
                cloud_gateway_pb2.ProcessStats(
                    name=proc_name,
                    cpu_percent=curr_cpu,
                    memory_rss_bytes=curr_mem,
                )
            )
        except (psutil.NoSuchProcess, OSError, AttributeError) as exc:
            logger.debug("Failed to sample daemon process metrics", error=str(exc))

        for p_ctx in list(self.running_processes.values()):
            if p_ctx and p_ctx.handle:
                pid = getattr(p_ctx.handle, "pid", None)
                if isinstance(pid, int) and psutil.pid_exists(pid):
                    try:
                        sub_p = psutil.Process(pid)
                        with sub_p.oneshot():
                            sub_cpu = sub_p.cpu_percent(interval=None)
                            sub_mem = sub_p.memory_info().rss
                        proc_stats.append(
                            cloud_gateway_pb2.ProcessStats(
                                name=f"subproc-{pid}",
                                cpu_percent=sub_cpu,
                                memory_rss_bytes=sub_mem,
                            )
                        )
                    except (psutil.NoSuchProcess, OSError) as exc:
                        logger.debug("Subprocess disappeared during telemetry collection", pid=pid, error=str(exc))
                        continue

        return cloud_gateway_pb2.BridgeStatus(
            metrics=self.build_metrics_snapshot(),
            bridge=self.build_bridge_snapshot(),
            process_stats=proc_stats,
            system=system_pb,
        )

    def build_handshake_snapshot(self) -> cloud_gateway_pb2.HandshakeSnapshot:
        return cloud_gateway_pb2.HandshakeSnapshot(
            synchronised=self.is_synchronized,
            attempts=self.handshake_attempts,
            successes=self.handshake_successes,
            failures=self.handshake_failures,
            failure_streak=self.handshake_failure_streak,
            last_error=self.last_handshake_error or "",
            last_unix=self.last_handshake_unix,
            last_duration=self.handshake_last_duration,
            backoff_until=self.handshake_backoff_until,
            rate_limit_until=self.handshake_rate_until,
            fatal_count=self.handshake_fatal_count,
            fatal_reason=self.handshake_fatal_reason or "",
            fatal_detail=self.handshake_fatal_detail or "",
            fatal_unix=self.handshake_fatal_unix,
            pending_nonce=bool(self.link_handshake_nonce),
            nonce_length=self.link_nonce_length,
        )

    def build_bridge_snapshot(self) -> cloud_gateway_pb2.BridgeSnapshot:
        versionpb_obj = None
        if self.mcu_version is not None:
            versionpb_obj = mcu_wire_pb2.VersionResponse(
                major=self.mcu_version[0],
                minor=self.mcu_version[1],
                patch=self.mcu_version[2],
            )

        return cloud_gateway_pb2.BridgeSnapshot(
            serial_link=cloud_gateway_pb2.SerialLinkSnapshot(
                connected=self.is_connected,
                writer_attached=self.serial_writer is not None,
                synchronised=self.is_synchronized,
            ),
            handshake=self.build_handshake_snapshot(),
            mcu_version=versionpb_obj,
            capabilities=self._mcu_capabilities,
        )

    def handshake_duration_since_start(self) -> float:
        if self.handshake_last_started <= 0.0:
            return 0.0
        return max(0.0, time.monotonic() - self.handshake_last_started)

    def __del__(self) -> None:
        """Best-effort close only; destructors must not reconfigure or allocate resources."""
        for resource_name in ("mailbox_queue", "mailbox_incoming_queue", "datastore_cache"):
            try:
                resource = getattr(self, resource_name, None)
                if resource is not None:
                    self._close_storage_resource(resource)
            except (lmdb.Error, OSError, RuntimeError, AttributeError):
                # Destructors are best-effort; explicit cleanup() records these failures.
                continue

    def cleanup(self) -> None:
        for resource in (self.mailbox_queue, self.mailbox_incoming_queue, self.datastore_cache):
            try:
                self._close_storage_resource(resource)
            except (lmdb.Error, OSError, RuntimeError, AttributeError) as exc:
                logger.debug("Storage resource closure notice during cleanup", error=str(exc))

        # Keep the now-closed queue objects in place. Recreating memory-backed
        # queues here would hide accidental post-cleanup use and can fail while
        # the storage constructor itself is the source of the failure.
        self.console_to_mcu_queue = collections.deque()
        self.datastore_cache = None

        while not self.cloud_publish_queue.empty():
            try:
                self.cloud_publish_queue.get_nowait()
            except asyncio.QueueEmpty:
                logger.debug("Cloud publish queue drained during cleanup")
                break
        self.cloud_publish_queue = _make_cloud_publish_queue(self.cloud_queue_limit)

        if self.running_processes:
            pids = [
                ctx.handle.pid
                for ctx in self.running_processes.values()
                if ctx and ctx.handle and isinstance(getattr(ctx.handle, "pid", None), int)
            ]
            for pid in pids:
                terminate_pid_tree(pid)
            for ctx in self.running_processes.values():
                if ctx and ctx.handle:
                    try:
                        ctx.handle.terminate()
                    except OSError as e:
                        logger.debug("Process termination cleanup notice", error=e)
            self.running_processes.clear()

        try:
            self.serial_tx_allowed.clear()
            self.link_sync_event.clear()
        except (lmdb.Error, OSError, RuntimeError, AttributeError) as e:
            logger.debug("State indicators cleanup notice", error=e)


def create_runtime_state(config: RuntimeConfig | dict[str, Any]) -> RuntimeState:
    from ..config.settings import load_runtime_config

    cfg = load_runtime_config(config) if isinstance(config, dict) else config

    state = RuntimeState(
        cloud_topic_prefix=cfg.topic_prefix,
        cloud_queue_limit=cfg.cloud_queue_limit,
        process_timeout=cfg.process_timeout,
        process_max_concurrent=cfg.process_max_concurrent,
        file_system_root=cfg.file_system_root,
        file_write_max_bytes=cfg.file_write_max_bytes,
        file_storage_quota_bytes=cfg.file_storage_quota_bytes,
        watchdog_enabled=cfg.watchdog_enabled,
        watchdog_interval=cfg.watchdog_interval,
        allow_non_tmp_paths=cfg.allow_non_tmp_paths,
        allowed_policy=cfg.allowed_policy,
        topic_authorization=cfg.topic_authorization,
    )
    state.serial_tx_allowed.set()
    state.configure()

    return state
