from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import tempfile
from unittest.mock import patch
from hypothesis import given, settings, strategies as st
import pytest

from tools.ci import export_bazel_firmware_reports as reports


class FakeSection:
    def __init__(self, name: str, size: int) -> None:
        self.name = name
        self.size = size

    def __getitem__(self, key: str) -> int:
        assert key == "sh_size"
        return self.size


class FakeElf:
    def __init__(self, sections: list[FakeSection]) -> None:
        self.sections = sections

    def iter_sections(self) -> list[FakeSection]:
        return self.sections


def patch_elf(monkeypatch: pytest.MonkeyPatch, sections: list[FakeSection]) -> None:
    def elf_factory(_stream: object) -> FakeElf:
        return FakeElf(sections)

    monkeypatch.setattr(reports, "ELFFile", cast(Any, elf_factory))


@settings(max_examples=20, deadline=None)
@given(
    text_b=st.integers(min_value=1000, max_value=200_000),
    data_b=st.integers(min_value=0, max_value=2_000),
    bss_b=st.integers(min_value=0, max_value=2_000),
    noinit_b=st.integers(min_value=0, max_value=512),
)
def test_measures_flash_and_sram_from_linked_elf(text_b: int, data_b: int, bss_b: int, noinit_b: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        elf_path = Path(tmp) / "firmware.elf"
        elf_path.write_bytes(b"ELF")
        sections = [
            FakeSection(".text", text_b),
            FakeSection(".data", data_b),
            FakeSection(".bss", bss_b),
            FakeSection(".noinit", noinit_b),
            FakeSection(".eeprom", 32),
        ]

        def _elf_factory(_stream: object) -> FakeElf:
            return FakeElf(sections)

        with patch.object(reports, "ELFFile", cast(Any, _elf_factory)):
            report = reports.measure_elf(elf_path)

        ram_used = data_b + bss_b + noinit_b
        assert report["measurement_source"] == "Bazel-linked ELF sections (pyelftools)"
        assert report["flash_used_bytes"] == text_b + data_b
        assert report["static_ram_used_bytes"] == ram_used
        assert report["static_ram_remaining_bytes"] == reports.BOARD_MEGA.max_ram - ram_used
        assert report["runtime_stack_peak_bytes"] is None


def test_rejects_elf_without_required_avr_sections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elf_path = tmp_path / "firmware.elf"
    elf_path.write_bytes(b"ELF")
    patch_elf(monkeypatch, [FakeSection(".text", 10)])

    with pytest.raises(ValueError, match="missing required AVR sections"):
        reports.measure_elf(elf_path)


def test_rejects_flash_overflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elf_path = tmp_path / "firmware.elf"
    elf_path.write_bytes(b"ELF")
    patch_elf(
        monkeypatch,
        [
            FakeSection(".text", reports.BOARD_MEGA.max_flash),
            FakeSection(".data", 1),
            FakeSection(".bss", 1),
        ],
    )

    with pytest.raises(ValueError, match="exceeds"):
        reports.measure_elf(elf_path)


def test_export_all_avr_examples_covers_six_sketches() -> None:
    assert set(reports.AVR_EXAMPLE_TARGETS) == {
        "BridgeControl",
        "BridgeBluetooth",
        "BridgeCloud",
        "BridgeWiFi",
        "CorrectedSmokeTest",
        "MeshFullServices",
    }
