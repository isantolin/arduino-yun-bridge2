"""Tests for the Pigweed/Bazel protocol-fuzzer emulator integration."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.emulation import protocol_fuzzer


def test_resolve_emulator_binary_uses_existing_bazel_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protocol_fuzzer, "REPO_ROOT", tmp_path)
    emulator = tmp_path / "bazel-bin/mcubridge-library-arduino/bridge_control_emulator"
    emulator.parent.mkdir(parents=True)
    emulator.write_bytes(b"emulator")

    def unexpected_bazel_lookup(_name: str) -> None:
        raise AssertionError("Bazel must not be invoked when the binary already exists")

    monkeypatch.setattr(protocol_fuzzer.shutil, "which", unexpected_bazel_lookup)

    assert protocol_fuzzer._resolve_emulator_binary() == emulator


def test_resolve_emulator_binary_builds_missing_bazel_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protocol_fuzzer, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(protocol_fuzzer.shutil, "which", lambda _name: "/usr/bin/bazel")
    commands: list[tuple[list[str], str, bool]] = []

    def fake_run(command: list[str], *, cwd: str, check: bool) -> None:
        commands.append((command, cwd, check))
        emulator = tmp_path / "bazel-bin/mcubridge-library-arduino/bridge_control_emulator"
        emulator.parent.mkdir(parents=True)
        emulator.write_bytes(b"emulator")

    monkeypatch.setattr(protocol_fuzzer.subprocess, "run", fake_run)

    resolved = protocol_fuzzer._resolve_emulator_binary()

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


def test_resolve_emulator_binary_fails_clearly_without_bazel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(protocol_fuzzer, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(protocol_fuzzer.shutil, "which", lambda _name: None)

    with pytest.raises(RuntimeError, match="Bazel is required"):
        protocol_fuzzer._resolve_emulator_binary()
