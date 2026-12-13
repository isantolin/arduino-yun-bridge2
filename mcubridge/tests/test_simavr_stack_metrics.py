from __future__ import annotations

import base64
import json
from pathlib import Path

from hypothesis import given, strategies as st
import pytest

from tools.emulation.stack_metrics import (
    extract_latest_mcu_stack_watermark,
    parse_mcu_stack_watermark_line,
    stack_watermark_metrics,
    write_stack_watermark_report,
)


@given(
    ramend=st.integers(min_value=0x200, max_value=0x10000),
    used=st.integers(min_value=0, max_value=0x200),
    heap_start=st.one_of(st.none(), st.integers(min_value=0, max_value=0x10000)),
)
def test_stack_watermark_metrics_property(ramend: int, used: int, heap_start: int | None) -> None:
    min_sp = ramend - used
    metrics = stack_watermark_metrics(min_sp=min_sp, ramend=ramend, heap_start=heap_start)
    assert metrics["stack_used_bytes"] == used
    if heap_start is None:
        assert metrics["stack_budget_bytes"] is None
        assert metrics["stack_margin_bytes"] is None
    else:
        assert metrics["stack_budget_bytes"] == ramend - heap_start
        assert metrics["stack_margin_bytes"] == min_sp - heap_start


@given(
    case=st.one_of(
        st.just((-1, 0x21FF, 0x1B11)),
        st.just((0x2200, 0x21FF, 0x1B11)),
        st.just((0x1C00, -1, 0x1B11)),
        st.integers(min_value=0x2200, max_value=0xFFFF).map(lambda sp: (sp, 0x21FF, 0x1B11)),
    )
)
def test_stack_watermark_rejects_invalid_addresses(case: tuple[int, int, int | None]) -> None:
    min_sp, ramend, heap_start = case
    with pytest.raises(ValueError, match="invalid AVR stack pointer|heap_start must be non-negative"):
        stack_watermark_metrics(min_sp, ramend, heap_start)


@given(
    arch=st.sampled_from(["SAMD21", "ESP32"]),
    budget=st.integers(min_value=1, max_value=65536),
    used_ratio=st.integers(min_value=0, max_value=100),
    encoded=st.booleans(),
)
def test_parse_mcu_stack_watermark_line_property(
    arch: str,
    budget: int,
    used_ratio: int,
    encoded: bool,
) -> None:
    used = (budget * used_ratio) // 100
    raw_msg = f"MCU_STACK_WATERMARK arch={arch} used={used} budget={budget}"
    if encoded:
        b64 = base64.b64encode(raw_msg.encode("ascii")).decode("ascii")
        line = "line='" + json.dumps({"log": f"${b64}", "raw": "[4D]", "event": "MCU log"}) + "'"
    else:
        line = raw_msg
    assert parse_mcu_stack_watermark_line(line) == {
        "arch": arch,
        "stack_used_bytes": used,
        "stack_budget_bytes": budget,
        "stack_margin_bytes": budget - used,
    }


def test_parse_mcu_stack_watermark_line_with_default_arch_fallback() -> None:
    line = "MCU_STACK_WATERMARK used=2416 budget=8192"
    assert parse_mcu_stack_watermark_line(line) is None
    assert parse_mcu_stack_watermark_line(line, default_arch="ESP32") == {
        "arch": "ESP32",
        "stack_used_bytes": 2416,
        "stack_budget_bytes": 8192,
        "stack_margin_bytes": 8192 - 2416,
    }
    assert extract_latest_mcu_stack_watermark([line], default_arch="ESP32") == {
        "arch": "ESP32",
        "stack_used_bytes": 2416,
        "stack_budget_bytes": 8192,
        "stack_margin_bytes": 8192 - 2416,
    }


@given(
    invalid_line=st.sampled_from(
        [
            "unrelated daemon log line",
            "MCU_STACK_WATERMARK arch=SAMD21 used=abc budget=1000",
            "MCU_STACK_WATERMARK arch=SAMD21 used=2000 budget=1000",
            "MCU_STACK_WATERMARK arch=ESP32 used=100 budget=0",
            "MCU_STACK_WATERMARK used=100 budget=1000",
            "line='" + json.dumps({"log": "$aGVsbG8gd29ybGQh====invalid", "event": "MCU log"}) + "'",
        ]
    )
)
def test_parse_mcu_stack_watermark_line_rejects_invalid_lines(invalid_line: str) -> None:
    assert parse_mcu_stack_watermark_line(invalid_line) is None


def test_extract_latest_mcu_stack_watermark_picks_most_recent_sample() -> None:
    lines = [
        "booting...",
        "MCU_STACK_WATERMARK arch=SAMD21 used=1200 budget=26112",
        "handling rpc...",
        "MCU_STACK_WATERMARK arch=SAMD21 used=1864 budget=26112",
        "teardown",
    ]
    assert extract_latest_mcu_stack_watermark(lines) == {
        "arch": "SAMD21",
        "stack_used_bytes": 1864,
        "stack_budget_bytes": 26112,
        "stack_margin_bytes": 26112 - 1864,
    }
    assert extract_latest_mcu_stack_watermark(["no watermark here"]) is None


def test_write_stack_watermark_report_persists_schema_v1(tmp_path: Path) -> None:
    report_path = write_stack_watermark_report(
        tmp_path,
        "arduino-samd-mkrwifi1010",
        stack_used_bytes=1864,
        stack_budget_bytes=26112,
        stack_margin_bytes=24248,
        extra={"arch": "SAMD21", "measurement_source": "samd21_sram_stack_paint_0xa5"},
    )
    assert report_path == tmp_path / "arduino-samd-mkrwifi1010_stack_watermark.json"
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload == {
        "arch": "SAMD21",
        "measurement_source": "samd21_sram_stack_paint_0xa5",
        "schema_version": 1,
        "stack_budget_bytes": 26112,
        "stack_margin_bytes": 24248,
        "stack_used_bytes": 1864,
        "target": "arduino-samd-mkrwifi1010",
    }

    with pytest.raises(ValueError, match="stack_used_bytes must be non-negative"):
        write_stack_watermark_report(
            tmp_path,
            "esp32-esp32-nano_nora",
            stack_used_bytes=-1,
            stack_budget_bytes=8192,
            stack_margin_bytes=8193,
        )

    with pytest.raises(ValueError, match="stack_budget_bytes must be positive"):
        write_stack_watermark_report(
            tmp_path,
            "esp32-esp32-nano_nora",
            stack_used_bytes=100,
            stack_budget_bytes=0,
            stack_margin_bytes=-100,
        )
