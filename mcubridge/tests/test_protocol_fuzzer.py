"""Tests for the Pigweed/Bazel protocol-fuzzer emulator integration."""

from __future__ import annotations

from pathlib import Path

import tempfile
from unittest.mock import patch
from hypothesis import given, settings, strategies as st
import pytest

from tools.emulation import protocol_fuzzer


@settings(max_examples=15)
@given(bin_name=st.from_regex(r"emu_[a-z0-9]{2,10}", fullmatch=True))
def test_resolve_emulator_binary_uses_configured_artifact(bin_name: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        emulator = tmp_path / "shared-build" / bin_name
        emulator.parent.mkdir(parents=True)
        emulator.write_bytes(b"emulator")

        def unexpected_bazel_lookup(_name: str) -> None:
            raise AssertionError("Bazel must not be invoked when a prebuilt emulator is configured")

        with (
            patch.object(protocol_fuzzer, "REPO_ROOT", tmp_path),
            patch.dict("os.environ", {"MCUBRIDGE_EMULATOR_BINARY": str(emulator)}),
            patch.object(protocol_fuzzer.shutil, "which", unexpected_bazel_lookup),
        ):
            assert protocol_fuzzer.resolve_emulator_binary() == emulator


def test_resolve_emulator_binary_uses_existing_bazel_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protocol_fuzzer, "REPO_ROOT", tmp_path)
    emulator = tmp_path / "bazel-bin/mcubridge-library-arduino/bridge_control_emulator"
    emulator.parent.mkdir(parents=True)
    emulator.write_bytes(b"emulator")

    def unexpected_bazel_lookup(_name: str) -> None:
        raise AssertionError("Bazel must not be invoked when the binary already exists")

    monkeypatch.setattr(protocol_fuzzer.shutil, "which", unexpected_bazel_lookup)

    assert protocol_fuzzer.resolve_emulator_binary() == emulator


def test_resolve_emulator_binary_builds_missing_bazel_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protocol_fuzzer, "REPO_ROOT", tmp_path)

    def find_bazel(_name: str) -> str:
        return "/usr/bin/bazel"

    monkeypatch.setattr(protocol_fuzzer.shutil, "which", find_bazel)
    commands: list[tuple[list[str], str, bool]] = []

    def fake_run(command: list[str], *, cwd: str, check: bool) -> None:
        commands.append((command, cwd, check))
        emulator = tmp_path / "bazel-bin/mcubridge-library-arduino/bridge_control_emulator"
        emulator.parent.mkdir(parents=True)
        emulator.write_bytes(b"emulator")

    monkeypatch.setattr(protocol_fuzzer.subprocess, "run", fake_run)

    resolved = protocol_fuzzer.resolve_emulator_binary()

    assert resolved.is_file()
    assert commands == [
        (
            [
                "/usr/bin/bazel",
                "build",
                "--config=arduino_host",
                "//mcubridge-library-arduino:bridge_control_emulator",
            ],
            str(tmp_path),
            True,
        )
    ]


def test_resolve_emulator_binary_fails_clearly_without_bazel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protocol_fuzzer, "REPO_ROOT", tmp_path)

    def find_missing_bazel(_name: str) -> None:
        return None

    monkeypatch.setattr(protocol_fuzzer.shutil, "which", find_missing_bazel)

    with pytest.raises(RuntimeError, match="Bazel is required"):
        protocol_fuzzer.resolve_emulator_binary()
