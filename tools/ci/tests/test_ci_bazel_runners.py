"""Unit tests for Bazel-invoked CI check, summary, and packaging runners."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from tools.ci import build_python_package, ci_summary, run_checks


def test_secrets_passes_on_placeholder_and_fails_on_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uci_dir = tmp_path / "mcubridge" / "uci-defaults"
    uci_dir.mkdir(parents=True)
    cfg = uci_dir / "99-mcubridge"
    cfg.write_text("serial_shared_secret='6368616e67656d65313233'\n", encoding="utf-8")
    monkeypatch.setattr(run_checks, "ROOT", tmp_path)

    run_checks.secrets()

    cfg.write_text("serial_shared_secret='super_secret_prod_token'\n", encoding="utf-8")
    with pytest.raises(typer.Exit) as exc_info:
        run_checks.secrets()
    assert exc_info.value.exit_code == 1


def test_validate_json_accepts_valid_and_rejects_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ci_summary, "ROOT", tmp_path)
    valid = tmp_path / "ok.json"
    valid.write_text('{"ok": true}\n', encoding="utf-8")
    ci_summary.validate_json([Path("ok.json")])

    broken = tmp_path / "bad.json"
    broken.write_text("{invalid", encoding="utf-8")
    with pytest.raises(typer.Exit) as exc_info:
        ci_summary.validate_json([Path("bad.json")])
    assert exc_info.value.exit_code == 1


def test_firmware_summary_renders_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_summary, "ROOT", tmp_path)
    report_dir = tmp_path / "arduino-logs" / "BridgeControl"
    report_dir.mkdir(parents=True)
    (report_dir / "resource_report.json").write_text(
        json.dumps(
            {
                "target": "atmega2560",
                "flash_used_bytes": 12000,
                "flash_limit_bytes": 253952,
                "static_ram_used_bytes": 1400,
                "static_ram_remaining_bytes": 6792,
                "elf_flash_used_bytes": 12000,
                "elf_static_ram_used_bytes": 1400,
            }
        ),
        encoding="utf-8",
    )
    simavr_dir = tmp_path / "simavr-logs"
    simavr_dir.mkdir()
    (simavr_dir / "mega_stack_watermark.json").write_text(
        json.dumps(
            {
                "target": "atmega2560",
                "stack_used_bytes": 512,
                "stack_budget_bytes": 2048,
                "stack_margin_bytes": 1536,
            }
        ),
        encoding="utf-8",
    )
    summary_file = tmp_path / "summary.md"
    ci_summary.firmware_summary(summary_file=summary_file)
    rendered = summary_file.read_text(encoding="utf-8")
    assert "atmega2560 / BridgeControl" in rendered
    assert "12000 B" in rendered
    assert "512 B" in rendered


def test_build_python_package_invokes_build_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build_python_package, "ROOT", tmp_path)
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], *, cwd: Path, check: bool) -> SimpleNamespace:
        assert cwd == tmp_path
        assert check is False
        captured.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(build_python_package.subprocess, "run", _fake_run)
    build_python_package.main(outdir=Path("dist"), no_isolation=True)
    assert len(captured) == 1
    assert captured[0][1:] == ["-m", "build", "--outdir", str(tmp_path / "dist"), "--no-isolation"]
