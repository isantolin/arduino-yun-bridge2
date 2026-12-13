"""Regression tests for Wave A Pigweed pw_log/pw_tokenizer & pw_bloat telemetry."""

from __future__ import annotations

from pathlib import Path

import tempfile
from hypothesis import given, settings, strategies as st
import pytest
from pw_hdlc.encode import ui_frame
from pw_tokenizer.encode import encode_token_and_args
from pw_tokenizer.tokens import pw_tokenizer_65599_hash

from mcubridge.config.settings import RuntimeConfig
from mcubridge.protocol import protocol
from mcubridge.state.context import RuntimeState
from mcubridge.transport.serial import SerialTransport
from tools.emulation.emulation_runner import resolve_firmware_token_database, setup_fake_uci
from tools.emulation.stack_metrics import extract_latest_mcu_stack_watermark


def test_resolve_firmware_token_database_priority(tmp_path: Path) -> None:
    """Prefer sibling tokens.csv over firmware.elf, and return None when absent."""
    fw_bin = tmp_path / "firmware_flash.bin"
    fw_bin.write_bytes(b"\x00")
    assert resolve_firmware_token_database(fw_bin) is None

    fw_elf = tmp_path / "firmware.elf"
    fw_elf.write_bytes(b"\x7fELF")
    assert resolve_firmware_token_database(fw_bin) == fw_elf
    assert resolve_firmware_token_database(fw_elf) == fw_elf

    empty_csv = tmp_path / "tokens.csv"
    empty_csv.write_text("", encoding="utf-8")
    assert resolve_firmware_token_database(fw_bin) == fw_elf

    empty_csv.write_text('f5db307c,          ,"","BRIDGE_SAFE_STATE"\n', encoding="utf-8")
    assert resolve_firmware_token_database(fw_bin) == empty_csv
    assert resolve_firmware_token_database(fw_elf) == empty_csv


@settings(max_examples=15)
@given(device_id=st.from_regex(r"tok-[a-z0-9]{2,8}", fullmatch=True))
def test_setup_fake_uci_exports_token_database(device_id: str) -> None:
    """Verify setup_fake_uci propagates MCUBRIDGE_TOKEN_DATABASE when provided."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tokens_csv = tmp_path / "tokens.csv"
        tokens_csv.write_text('f5db307c,          ,"","BRIDGE_SAFE_STATE"\n', encoding="utf-8")
        _, _, daemon_env = setup_fake_uci(
            "/dev/null",
            device_id=device_id,
            base_dir=tmp_path / "node",
            token_database=tokens_csv,
        )
        assert daemon_env["MCUBRIDGE_TOKEN_DATABASE"] == str(tokens_csv)


@pytest.mark.asyncio
async def test_tokenized_stack_watermark_roundtrip_to_stack_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify tokenized MCU_STACK_WATERMARK logs detokenize and parse cleanly."""
    fmt = "MCU_STACK_WATERMARK arch=SAMD21 used=%u budget=%u"
    token = pw_tokenizer_65599_hash(fmt)
    tokens_csv = tmp_path / "tokens.csv"
    tokens_csv.write_text(f'{token:08x},          ,"","{fmt}"\n', encoding="utf-8")
    monkeypatch.setenv("MCUBRIDGE_TOKEN_DATABASE", str(tokens_csv))

    state = RuntimeState()
    try:
        config = RuntimeConfig()
        # This fixture sends a plaintext HDLC log frame; keep the transport in
        # the explicitly unencrypted mode rather than inheriting CI/UCI secrets.
        config.serial_shared_secret = b""
        transport = SerialTransport(config, state, None)
        payload = encode_token_and_args(token, 1824, 26112)
        decoded = transport.decode_log_payload(payload)
        assert decoded == "MCU_STACK_WATERMARK arch=SAMD21 used=1824 budget=26112"

        watermark = extract_latest_mcu_stack_watermark([f'2026-11-23 [info] MCU log log="{decoded}"'])
        assert watermark is not None
        assert watermark["arch"] == "SAMD21"
        assert watermark["stack_used_bytes"] == 1824
        assert watermark["stack_budget_bytes"] == 26112
        assert watermark["stack_margin_bytes"] == 26112 - 1824

        # Also exercise full HDLC channel decoding and its frame accounting.
        await transport.feed_data(ui_frame(protocol.HDLC_ADDRESS_LOG, payload))
        assert state.metrics.pw_log_frames_received == 1
        assert state.metrics.pw_log_detokenize_failures == 0
    finally:
        state.cleanup()


def test_pw_log_plain_text_fallback_and_binary_decode_failure_are_counted() -> None:
    """Readable diagnostics survive fallback; undecodable binary increments the failure metric."""
    state = RuntimeState()
    try:
        transport = SerialTransport(RuntimeConfig(), state, None)
        assert transport.decode_log_payload(b"plain diagnostic\n") == "plain diagnostic"
        assert state.metrics.pw_log_detokenize_failures == 0

        undecodable = transport.decode_log_payload(b"\x00\xff")
        assert undecodable
        assert state.metrics.pw_log_detokenize_failures == 1
    finally:
        state.cleanup()


def test_pw_tokenizer_loads_multi_target_database_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One detokenizer resolves tokens emitted by multiple supported firmware targets."""
    database = tmp_path / "token_databases"
    database.mkdir()
    formats = {
        "mega.pw_tokenizer.csv": "AVR Mega booted",
        "samd.pw_tokenizer.csv": "SAMD21 booted",
        "esp32.pw_tokenizer.csv": "ESP32-S3 booted",
    }
    encoded: list[tuple[int, str]] = []
    for filename, message in formats.items():
        token = pw_tokenizer_65599_hash(message)
        (database / filename).write_text(
            f'{token:08x},          ,"","{message}"\n',
            encoding="utf-8",
        )
        encoded.append((token, message))

    monkeypatch.setenv("MCUBRIDGE_TOKEN_DATABASE", str(database))
    state = RuntimeState()
    try:
        transport = SerialTransport(RuntimeConfig(), state, None)
        for token, message in encoded:
            assert transport.decode_log_payload(encode_token_and_args(token)) == message
        assert state.metrics.pw_log_detokenize_failures == 0
    finally:
        state.cleanup()
