from __future__ import annotations

from pathlib import Path
from typing import Any, cast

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


def test_measures_flash_and_sram_from_linked_elf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elf_path = tmp_path / "firmware.elf"
    elf_path.write_bytes(b"ELF")
    patch_elf(
        monkeypatch,
        [
            FakeSection(".text", 100_000),
            FakeSection(".data", 512),
            FakeSection(".bss", 1_024),
            FakeSection(".noinit", 64),
            FakeSection(".eeprom", 32),
        ],
    )

    report = reports.measure_elf(elf_path)

    assert report["measurement_source"] == "Bazel-linked ELF sections (pyelftools)"
    assert report["flash_used_bytes"] == 100_512
    assert report["static_ram_used_bytes"] == 1_600
    assert report["static_ram_remaining_bytes"] == 6_592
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
