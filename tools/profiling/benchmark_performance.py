#!/usr/bin/env python3
"""Unified Performance Benchmark and Memory Profiler for MCU Bridge 2 (SIL-2 / MIL-SPEC).

Measures HDLC framing, ChaCha20-Poly1305 AEAD, Protobuf wire serialization,
LMDB cache throughput, process memory (RSS/VMS/tracemalloc), and module import cost.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass
import importlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc
from typing import Annotated

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from pw_hdlc.decode import FrameDecoder
from pw_hdlc.encode import ui_frame
from pw_rpc import packets as pw_packets
from pw_rpc.descriptors import RpcIds
import typer

from mcubridge.protocol import mcu_wire_pb2 as pb
from mcubridge.protocol import protocol
from mcubridge.state.storage import LmdbCache

os.environ.setdefault("CRYPTOGRAPHY_OPENSSL_NO_LEGACY", "1")

app = typer.Typer(add_completion=False)

_CORE_MODULES = (
    "mcubridge.protocol.structures",
    "mcubridge.protocol.protocol",
    "mcubridge.services.runtime",
    "mcubridge.services.handshake",
    "mcubridge.transport.serial",
    "mcubridge.state.storage",
)


@dataclass(slots=True)
class BenchmarkMetric:
    name: str
    operations: int
    duration_sec: float
    ops_per_sec: float
    throughput_mb_s: float
    latency_us_per_op: float


def _metric(name: str, iterations: int, payload_bytes: int, duration_sec: float) -> BenchmarkMetric:
    return BenchmarkMetric(
        name=name,
        operations=iterations,
        duration_sec=duration_sec,
        ops_per_sec=iterations / duration_sec,
        throughput_mb_s=(payload_bytes * iterations) / (duration_sec * 1024 * 1024),
        latency_us_per_op=(duration_sec / iterations) * 1_000_000,
    )


def _measure(name: str, iterations: int, payload_bytes: int, fn: Callable[[], object]) -> BenchmarkMetric:
    start = time.perf_counter()
    for _ in range(iterations):
        fn()
    return _metric(name, iterations, payload_bytes, time.perf_counter() - start)


def benchmark_hdlc_framing(iterations: int = 20_000) -> list[BenchmarkMetric]:
    """Benchmark raw HDLC encoding and decoding."""
    payload = b"\x01\x02\x03\x00\x05\x06\x07\x00\x09\x10\x11\x12\x13\x14\x15" * 4
    encoded = ui_frame(1, payload)
    return [
        _measure("HDLC Encode", iterations, len(payload), lambda: ui_frame(1, payload)),
        _measure("HDLC Decode", iterations, len(payload), lambda: list(FrameDecoder().process(encoded))),
    ]


def benchmark_aead_crypto(iterations: int = 10_000) -> list[BenchmarkMetric]:
    """Benchmark ChaCha20-Poly1305 AEAD encryption and decryption."""
    chacha = ChaCha20Poly1305(ChaCha20Poly1305.generate_key())
    nonce = os.urandom(12)
    aad = b"HEADER_AAD_DATA"
    data = b"PAYLOAD_TO_ENCRYPT_12345678901234567890" * 2
    encrypted = chacha.encrypt(nonce, data, aad)
    return [
        _measure("ChaCha20-Poly1305 Encrypt", iterations, len(data), lambda: chacha.encrypt(nonce, data, aad)),
        _measure("ChaCha20-Poly1305 Decrypt", iterations, len(data), lambda: chacha.decrypt(nonce, encrypted, aad)),
    ]


def benchmark_protobuf_serialization(iterations: int = 20_000) -> list[BenchmarkMetric]:
    """Benchmark Protobuf message serialization and parsing."""
    msg = pb.DigitalWrite(pin=13, value=1)
    serialized = msg.SerializeToString()

    def _parse() -> None:
        pb.DigitalWrite().ParseFromString(serialized)

    return [
        _measure("Protobuf Serialize (DigitalWrite)", iterations, len(serialized), msg.SerializeToString),
        _measure("Protobuf Parse (DigitalWrite)", iterations, len(serialized), _parse),
    ]


def benchmark_lmdb_storage(iterations: int = 10_000) -> list[BenchmarkMetric]:
    """Benchmark LMDB embedded cache put and get."""

    async def _run() -> list[BenchmarkMetric]:
        cache = LmdbCache(":memory:")
        data = b"KEY_VALUE_PERSISTED_STATE_BYTES_12345"

        start = time.perf_counter()
        for i in range(iterations):
            await cache.set(f"key_{i % 100}", data)
        put_metric = _metric("LMDB Cache Put", iterations, len(data), time.perf_counter() - start)

        start = time.perf_counter()
        for i in range(iterations):
            await cache.get(f"key_{i % 100}")
        get_metric = _metric("LMDB Cache Get", iterations, len(data), time.perf_counter() - start)
        return [put_metric, get_metric]

    return asyncio.run(_run())


def benchmark_rpc_frames(iterations: int = 20_000) -> list[BenchmarkMetric]:
    """Benchmark full RPC frame construction and parsing with Pigweed HDLC."""
    msg = pb.DigitalWrite(pin=13, value=1)
    op = protocol.get_operation("rpc.pb.GpioService/DigitalWrite")
    assert op is not None
    assert op.service_id is not None
    assert op.method_id is not None
    sid, mid = op.service_id, op.method_id

    start = time.perf_counter()
    raw_frames = [
        ui_frame(
            protocol.HDLC_ADDRESS_RPC,
            pw_packets.encode_request(RpcIds(protocol.HDLC_ADDRESS_RPC, sid, mid, i), msg),
        )
        for i in range(iterations)
    ]
    build_metric = _metric(
        "ui_frame(pw_rpc.encode_request()) Frame", iterations, len(raw_frames[0]), time.perf_counter() - start
    )

    sample = raw_frames[0]

    def _decode() -> None:
        for frame in FrameDecoder().process(sample):
            if frame.ok():
                pw_packets.decode(frame.data)

    return [build_metric, _measure("decode_hdlc_rpc() Frame", iterations, len(sample), _decode)]


def measure_module_audit() -> list[tuple[str, float, float, str]]:
    """Audit core python modules for import latency and disk footprint."""
    results: list[tuple[str, float, float, str]] = []
    for mod in _CORE_MODULES:
        start = time.perf_counter()
        try:
            importlib.import_module(mod)
        except (ImportError, AttributeError, ValueError, OSError):
            continue
        dur_ms = (time.perf_counter() - start) * 1000
        size_kb = 0.0
        try:
            spec = importlib.util.find_spec(mod)
            if spec and spec.origin:
                size_kb = Path(spec.origin).stat().st_size / 1024
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"Diagnostic: Unable to measure file size for module {mod}: {exc}\n")
        results.append((mod, dur_ms, size_kb, "🟢 Optimized" if dur_ms < 50 else "🟡 Heavy"))
    return results


def measure_top_symbols() -> list[tuple[str, float, int]]:
    """Capture top memory-allocated symbols and traceback locations."""
    top_stats = tracemalloc.take_snapshot().statistics("traceback")[:10]
    return [
        (f"{Path(s.traceback[0].filename).name}:{s.traceback[0].lineno}", s.size / 1024, s.count) for s in top_stats
    ]


def _process_memory_mib() -> tuple[float, float]:
    try:
        import psutil

        mem = psutil.Process().memory_info()
        return mem.rss / (1024 * 1024), mem.vms / (1024 * 1024)
    except (ImportError, AttributeError, OSError) as exc:
        sys.stderr.write(f"Diagnostic: psutil memory info not available: {exc}\n")
        return 0.0, 0.0


def _render_report(
    rss_mb: float,
    vms_mb: float,
    peak_kib: float,
    module_stats: list[tuple[str, float, float, str]],
    top_symbols: list[tuple[str, float, int]],
    all_metrics: list[BenchmarkMetric],
) -> str:
    lines = [
        "### 🖥️ Daemon Resource Profile",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
        f"| Total Runtime RAM (RSS) | `{rss_mb:.2f} MiB` |",
        f"| Process Virtual Memory (VMS) | `{vms_mb:.2f} MiB` |",
        f"| Peak Traced Allocations | `{peak_kib:.2f} KiB` |",
        "",
        "### 🐍 Python Architecture Profiling",
        "",
    ]
    if module_stats:
        tot_dur = sum(m[1] for m in module_stats)
        tot_sz = sum(m[2] for m in module_stats)
        lines.extend(
            [
                "#### 🔍 Module Audit (Time & Size)",
                "| Module | Import Time (ms) | Disk Size (KB) | Status |",
                "| :--- | :---: | :---: | :--- |",
                *(f"| `{mod}` | {dur:.2f} | {sz:.1f} | {st} |" for mod, dur, sz, st in module_stats),
                f"| **TOTAL** | **{tot_dur:.2f}** | **{tot_sz:.1f}** | |",
                "",
            ]
        )
    if top_symbols:
        lines.extend(
            [
                "#### 🧠 RAM Symbols (Top Allocations)",
                "| Source (File:Line) | Allocation (KB) | Obj Count |",
                "| :--- | :---: | :---: |",
                *(f"| `{sym}` | {sz:.1f} | {cnt} |" for sym, sz, cnt in top_symbols),
                "",
            ]
        )
    lines.extend(
        [
            "### ⚡ Performance Benchmark Matrix",
            "",
            "| Operation / Subsystem | Iterations | Total Time (s) | Ops/Sec | Throughput (MB/s) | Latency (µs/op) |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
            *(
                f"| **{m.name}** | {m.operations:,} | {m.duration_sec:.3f} | "
                f"{m.ops_per_sec:,.0f} | {m.throughput_mb_s:.2f} | {m.latency_us_per_op:.2f} |"
                for m in all_metrics
            ),
        ]
    )
    return "\n".join(lines) + "\n"


@app.command()
def main(
    output_file: Annotated[
        Path | None,
        typer.Option("--output", "-o", description="Write report to markdown file"),
    ] = None,
    iterations: Annotated[int, typer.Option("--iterations", "-n", description="Benchmark iterations")] = 5000,
    json_path: Annotated[
        Path | None,
        typer.Option("--json", description="Path to write JSON benchmark metrics"),
    ] = None,
    github_step_summary: Annotated[
        Path | None, typer.Option("--github-step-summary", description="Path to GitHub step summary markdown")
    ] = None,
) -> None:
    """Run full benchmark suite and report memory metrics."""
    if workspace := os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(workspace)
    tracemalloc.start()

    print("🚀 Running MCU Bridge 2 Performance Benchmarks...")
    capped = min(iterations, 10_000)
    all_metrics = [
        *benchmark_hdlc_framing(iterations=iterations),
        *benchmark_rpc_frames(iterations=iterations),
        *benchmark_aead_crypto(iterations=capped),
        *benchmark_protobuf_serialization(iterations=iterations),
        *benchmark_lmdb_storage(iterations=capped),
    ]
    module_stats = measure_module_audit()
    top_symbols = measure_top_symbols()
    _, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    rss_mb, vms_mb = _process_memory_mib()
    peak_kib = peak_mem / 1024
    report_text = _render_report(rss_mb, vms_mb, peak_kib, module_stats, top_symbols, all_metrics)
    print("\n" + report_text)

    if output_file:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(report_text, encoding="utf-8")
        print(f"✅ Report saved to {output_file}")

    summary_dest = github_step_summary or (Path(p) if (p := os.environ.get("GITHUB_STEP_SUMMARY")) else None)
    if summary_dest:
        summary_dest.parent.mkdir(parents=True, exist_ok=True)
        with summary_dest.open("a", encoding="utf-8") as f:
            f.write(report_text + "\n")
        print(f"✅ Step summary saved to {summary_dest}")

    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, object] = {
            "traced_peak_kib": peak_kib,
            "process_rss_mib": rss_mb,
            "process_vms_mib": vms_mb,
            "metrics": [asdict(m) for m in all_metrics],
        }
        json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"✅ JSON metrics saved to {json_path}")


if __name__ == "__main__":
    app()
