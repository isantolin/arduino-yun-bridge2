from __future__ import annotations

from pathlib import Path

from hypothesis import given, strategies as st
import pytest

from tools.ci.firmware_resource_report import (
    parse_avr_sections,
    parse_build_summary,
    parse_stack_usage,
)


def test_parses_arduino_cli_summary_with_thousands_separators() -> None:
    report = parse_build_summary(
        "Sketch uses 123,456 bytes (48%) of program storage space. "
        "Maximum is 253,952 bytes.\n"
        "Global variables use 2,048 bytes (25%) of dynamic memory, "
        "leaving 6,144 bytes for local variables. Maximum is 8,192 bytes.\n"
    )
    assert report["flash_used_bytes"] == 123456
    assert report["flash_limit_bytes"] == 253952
    assert report["static_ram_used_bytes"] == 2048
    assert report["static_ram_remaining_bytes"] == 6144
    assert report["static_ram_limit_bytes"] == 8192


def test_rejects_incomplete_cli_summary() -> None:
    with pytest.raises(ValueError, match="resource summary is incomplete"):
        parse_build_summary("Sketch uses 123 bytes.\n")


@given(
    text_b=st.integers(min_value=100, max_value=200000),
    data_b=st.integers(min_value=0, max_value=4000),
    bss_b=st.integers(min_value=0, max_value=4000),
    noinit_b=st.integers(min_value=0, max_value=1024),
)
def test_calculates_avr_flash_and_static_ram_sections(
    text_b: int, data_b: int, bss_b: int, noinit_b: int
) -> None:
    raw = f".text {text_b} 0\n.data {data_b} 8388864\n.bss {bss_b} 8389064\n.noinit {noinit_b} 8389764\n"
    report = parse_avr_sections(raw)
    assert report["elf_flash_used_bytes"] == text_b + data_b
    assert report["elf_static_ram_used_bytes"] == data_b + bss_b + noinit_b
    assert report["elf_text_bytes"] == text_b


def test_rejects_incomplete_avr_sections() -> None:
    with pytest.raises(ValueError, match="missing one of"):
        parse_avr_sections(".text 100 0\n.data 10 100\n")


def test_reports_unavailable_gcc_stack_usage_records(tmp_path: Path) -> None:
    report = parse_stack_usage(tmp_path)
    assert report["stack_usage_entries"] == 0
    assert report["stack_usage_max_frame_bytes"] is None
    assert "no GCC .su records found" in report["stack_usage_scope"]


def test_summarizes_gcc_per_function_stack_usage(tmp_path: Path) -> None:
    (tmp_path / "Bridge.su").write_text(
        "Bridge.cpp:10:4:BridgeClass::process\t32\tstatic\n"
        "Bridge.cpp:20:2:BridgeClass::callback\t48\tdynamic,bounded\n",
        encoding="utf-8",
    )
    report = parse_stack_usage(tmp_path)
    assert report["stack_usage_entries"] == 2
    assert report["stack_usage_dynamic_entries"] == 1
    assert report["stack_usage_max_frame_bytes"] == 48
    assert report["stack_usage_max_frame_function"] == "BridgeClass::callback"
    assert "not a cumulative call-chain" in report["stack_usage_scope"]
