from __future__ import annotations

import subprocess
from pathlib import Path

from hypothesis import given, strategies as st
import pytest

from tools.boards import BOARD_MEGA, BOARD_MKRWIFI1010, BOARD_NANO_ESP32
from tools.ci.bazel_firmware import (
    AVR_EXAMPLE_TARGETS,
    ESP32_EXAMPLE_TARGETS,
    build_firmware_with_bazel,
    resolve_firmware_spec,
)


def test_resolve_firmware_spec_maps_avr_and_esp32_examples() -> None:
    mega_ctrl = resolve_firmware_spec(
        Path("mcubridge-library-arduino/examples/BridgeControl/BridgeControl.ino"),
        BOARD_MEGA.fqbn,
    )
    assert mega_ctrl is not None
    assert mega_ctrl.bazel_config == "--config=avr"
    assert mega_ctrl.elf_target == AVR_EXAMPLE_TARGETS["BridgeControl"]

    mega_mesh = resolve_firmware_spec("MeshFullServices", BOARD_MEGA.fqbn)
    assert mega_mesh is not None
    assert mega_mesh.elf_target == "//mcubridge-library-arduino:mesh_full_services_mega2560"

    esp_qemu = resolve_firmware_spec("BridgeControl", BOARD_NANO_ESP32.fqbn, qemu=True)
    assert esp_qemu is not None
    assert esp_qemu.bazel_config == "--config=esp32s3_target"
    assert esp_qemu.elf_target == "//mcubridge-library-arduino:bridge_firmware_nano_esp32_qemu"
    assert esp_qemu.flash_image_target == "//:bridge_nano_esp32_qemu_flash_image"

    esp_wifi = resolve_firmware_spec("BridgeWiFi", BOARD_NANO_ESP32.fqbn, qemu=True)
    assert esp_wifi is not None
    assert esp_wifi.elf_target == ESP32_EXAMPLE_TARGETS["BridgeWiFi"]
    assert esp_wifi.flash_image_target is None


def test_resolve_firmware_spec_returns_none_for_paused_samd21() -> None:
    assert resolve_firmware_spec("BridgeControl", BOARD_MKRWIFI1010.fqbn) is None


@given(
    sketch=st.from_regex(r"Unknown[A-Za-z0-9]{2,12}", fullmatch=True),
    bad_fqbn=st.from_regex(r"arduino:[a-z_]{3,10}:[a-z0-9]{3,10}", fullmatch=True),
)
def test_resolve_firmware_spec_rejects_unknown_sketch_or_board(sketch: str, bad_fqbn: str) -> None:
    with pytest.raises(ValueError, match="no AVR Bazel target"):
        resolve_firmware_spec(sketch, BOARD_MEGA.fqbn)
    with pytest.raises(ValueError, match="Unsupported board FQBN"):
        resolve_firmware_spec("BridgeControl", bad_fqbn)


def test_build_firmware_with_bazel_returns_none_for_samd21(tmp_path: Path) -> None:
    assert build_firmware_with_bazel("BridgeControl", BOARD_MKRWIFI1010.fqbn, tmp_path) is None


def test_query_target_files_preserves_symlinked_elf_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.ci import bazel_firmware

    bin_path = tmp_path / "bazel-out" / "k8-fastbuild" / "bin" / "bridge_firmware_mega2560_bin"
    elf_symlink = tmp_path / "bazel-out" / "k8-fastbuild" / "bin" / "bridge_firmware_mega2560.elf"
    hex_path = tmp_path / "bazel-out" / "k8-fastbuild" / "bin" / "bridge_firmware_mega2560.hex"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_bytes(b"ELF")
    hex_path.write_text(":00000001FF\n", encoding="utf-8")
    elf_symlink.symlink_to(bin_path)

    def fake_subprocess_run(
        cmd: list[str],
        *,
        cwd: Path,
        check: bool,
        capture_output: bool,
        text: bool,
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == tmp_path
        assert check is False
        assert capture_output is True
        assert text is True
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                "bazel-out/k8-fastbuild/bin/bridge_firmware_mega2560.elf\n"
                "bazel-out/k8-fastbuild/bin/bridge_firmware_mega2560.hex\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(bazel_firmware.subprocess, "run", fake_subprocess_run)

    files = bazel_firmware.query_target_files(tmp_path, "--config=avr", "//mcubridge-library-arduino:test")
    assert [path.suffix for path in files] == [".elf", ".hex"]
    assert files[0].name == "bridge_firmware_mega2560.elf"
