#!/usr/bin/env python3
"""Canonical Bazel firmware builder and metadata extractor for Bridge sketches."""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tools.arduino_core_metadata import resolve_core_metadata, write_metadata_json
from tools.boards import BOARD_MEGA, BOARD_MKRWIFI1010, BOARD_NANO_ESP32

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class BazelFirmwareSpec:
    """Mapping from an Arduino sketch and FQBN to canonical Bazel targets."""

    sketch_name: str
    fqbn: str
    bazel_config: str
    elf_target: str
    flash_image_target: str | None = None


@dataclass(frozen=True, slots=True)
class BazelFirmwareArtifacts:
    """Materialized outputs produced from a canonical Bazel firmware build."""

    elf_path: Path
    hex_path: Path | None
    flash_image_path: Path | None
    tokens_csv_path: Path
    metadata_json_path: Path | None


AVR_EXAMPLE_TARGETS: Final[dict[str, str]] = {
    "BridgeControl": "//mcubridge-library-arduino:bridge_firmware_mega2560",
    "BridgeBluetooth": "//mcubridge-library-arduino:bridge_bluetooth_mega2560",
    "BridgeCloud": "//mcubridge-library-arduino:bridge_cloud_mega2560",
    "BridgeWiFi": "//mcubridge-library-arduino:bridge_wifi_mega2560",
    "CorrectedSmokeTest": "//mcubridge-library-arduino:corrected_smoke_test_mega2560",
    "MeshFullServices": "//mcubridge-library-arduino:mesh_full_services_mega2560",
}

ESP32_EXAMPLE_TARGETS: Final[dict[str, str]] = {
    "BridgeControl": "//mcubridge-library-arduino:bridge_firmware_nano_esp32",
    "BridgeBluetooth": "//mcubridge-library-arduino:bridge_bluetooth_nano_esp32",
    "BridgeCloud": "//mcubridge-library-arduino:bridge_cloud_nano_esp32",
    "BridgeWiFi": "//mcubridge-library-arduino:bridge_wifi_nano_esp32",
    "CorrectedSmokeTest": "//mcubridge-library-arduino:corrected_smoke_test_nano_esp32",
    "MeshFullServices": "//mcubridge-library-arduino:mesh_full_services_nano_esp32",
}

ESP32_QEMU_TARGETS: Final[dict[str, tuple[str, str]]] = {
    "BridgeControl": (
        "//mcubridge-library-arduino:bridge_firmware_nano_esp32_qemu",
        "//:bridge_nano_esp32_qemu_flash_image",
    ),
    "MeshFullServices": (
        "//mcubridge-library-arduino:mesh_full_services_nano_esp32_qemu",
        "//:mesh_full_services_nano_esp32_qemu_flash_image",
    ),
}


def normalize_sketch_name(sketch: str | Path) -> str:
    """Extract the canonical Arduino sketch name from a file or directory path."""
    path = Path(sketch)
    return path.stem if path.suffix == ".ino" else path.name


def resolve_firmware_spec(
    sketch: str | Path,
    fqbn: str,
    *,
    qemu: bool = True,
) -> BazelFirmwareSpec | None:
    """Resolve the Bazel firmware spec for a sketch and board, or ``None`` if unsupported."""
    sketch_name = normalize_sketch_name(sketch)
    if fqbn == BOARD_MKRWIFI1010.fqbn or fqbn.startswith("arduino:samd:"):
        return None
    if fqbn == BOARD_MEGA.fqbn:
        target = AVR_EXAMPLE_TARGETS.get(sketch_name)
        if target is None:
            raise ValueError(f"Sketch '{sketch_name}' has no AVR Bazel target in mcubridge-library-arduino/BUILD.bazel")
        return BazelFirmwareSpec(
            sketch_name=sketch_name,
            fqbn=fqbn,
            bazel_config="--config=avr",
            elf_target=target,
        )
    if fqbn == BOARD_NANO_ESP32.fqbn:
        if qemu and sketch_name in ESP32_QEMU_TARGETS:
            elf_target, flash_target = ESP32_QEMU_TARGETS[sketch_name]
            return BazelFirmwareSpec(
                sketch_name=sketch_name,
                fqbn=fqbn,
                bazel_config="--config=esp32s3_target",
                elf_target=elf_target,
                flash_image_target=flash_target,
            )
        target = ESP32_EXAMPLE_TARGETS.get(sketch_name)
        if target is None:
            raise ValueError(
                f"Sketch '{sketch_name}' has no ESP32-S3 Bazel target in mcubridge-library-arduino/BUILD.bazel"
            )
        flash_target = "//:bridge_nano_esp32_flash_image" if sketch_name == "BridgeControl" else None
        return BazelFirmwareSpec(
            sketch_name=sketch_name,
            fqbn=fqbn,
            bazel_config="--config=esp32s3_target",
            elf_target=target,
            flash_image_target=flash_target,
        )
    raise ValueError(f"Unsupported board FQBN for Bazel firmware build: {fqbn}")


def _run(command: list[str], *, cwd: Path) -> str:
    result = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(command)}\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout


def query_target_files(workspace: Path, bazel_config: str, target: str) -> list[Path]:
    """Return existing workspace-resolved files emitted by ``target``."""
    raw_output = _run(["bazel", "cquery", bazel_config, "--output=files", target], cwd=workspace)
    resolved: list[Path] = []
    for line in raw_output.splitlines():
        token = line.strip()
        if not token:
            continue
        candidate = Path(token)
        if not candidate.is_absolute():
            candidate = workspace / candidate
        # Keep Bazel output filenames intact: .elf outputs frequently symlink to *_bin.
        if candidate.is_file() and candidate not in resolved:
            resolved.append(candidate)
    return resolved


def extract_token_database(elf_path: Path, tokens_csv: Path, *, cwd: Path) -> Path:
    """Extract a Pigweed tokenizer CSV database from ``elf_path``."""
    tokens_csv.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            sys.executable,
            "-m",
            "pw_tokenizer.database",
            "create",
            "--type",
            "csv",
            "--force",
            "-d",
            str(tokens_csv),
            str(elf_path),
        ],
        cwd=cwd,
    )
    if not tokens_csv.is_file() or tokens_csv.stat().st_size == 0:
        raise RuntimeError(f"Pigweed tokenizer extraction produced no CSV entries for {elf_path}")
    return tokens_csv


def build_firmware_with_bazel(
    sketch: str | Path,
    fqbn: str,
    output_dir: Path,
    *,
    repo_root: Path = REPO_ROOT,
    qemu: bool = True,
    skip_build: bool = False,
) -> BazelFirmwareArtifacts | None:
    """Build ``sketch`` for ``fqbn`` with Bazel and stage ELF/HEX/image/token artifacts."""
    spec = resolve_firmware_spec(sketch, fqbn, qemu=qemu)
    if spec is None:
        return None

    workspace = repo_root.resolve()
    resolved_out = output_dir if output_dir.is_absolute() else workspace / output_dir
    resolved_out.mkdir(parents=True, exist_ok=True)

    targets = [spec.elf_target]
    if spec.flash_image_target is not None:
        targets.append(spec.flash_image_target)

    if not skip_build:
        _run(["bazel", "build", spec.bazel_config, *targets], cwd=workspace)

    elf_files = query_target_files(workspace, spec.bazel_config, spec.elf_target)
    elf_candidates = [
        path for path in elf_files if path.suffix == ".elf" or (fqbn == BOARD_NANO_ESP32.fqbn and path.suffix != ".bin")
    ]
    if len(elf_candidates) != 1:
        raise RuntimeError(
            f"Expected exactly one ELF from {spec.elf_target}, found {len(elf_candidates)}: "
            + ", ".join(str(p) for p in elf_candidates)
        )
    exported_elf = resolved_out / "firmware.elf"
    shutil.copy2(elf_candidates[0], exported_elf)

    hex_candidates = [path for path in elf_files if path.suffix == ".hex"]
    exported_hex: Path | None = None
    if hex_candidates:
        exported_hex = resolved_out / "firmware.hex"
        shutil.copy2(hex_candidates[0], exported_hex)

    exported_flash: Path | None = None
    if spec.flash_image_target is not None:
        flash_files = [
            path
            for path in query_target_files(workspace, spec.bazel_config, spec.flash_image_target)
            if path.suffix == ".bin"
        ]
        if len(flash_files) != 1:
            raise RuntimeError(f"Expected one flash .bin from {spec.flash_image_target}, found {len(flash_files)}")
        exported_flash = resolved_out / "firmware_flash.bin"
        shutil.copy2(flash_files[0], exported_flash)

    tokens_csv = extract_token_database(exported_elf, resolved_out / "tokens.csv", cwd=workspace)

    metadata_path: Path | None = None
    if shutil.which("arduino-cli") is not None:
        metadata_json = resolved_out / "arduino_core_metadata.json"
        write_metadata_json(resolve_core_metadata(fqbn), metadata_json)
        metadata_path = metadata_json

    return BazelFirmwareArtifacts(
        elf_path=exported_elf,
        hex_path=exported_hex,
        flash_image_path=exported_flash,
        tokens_csv_path=tokens_csv,
        metadata_json_path=metadata_path,
    )
