"""PTY pre-drain must hand back the target's boot output instead of discarding it."""

from __future__ import annotations

import os
from pathlib import Path
import pty
import tty

from hypothesis import given, settings, strategies as st

from tools.emulation.process_utils import drain_pty_nonblocking


@settings(max_examples=15)
@given(payload=st.binary(min_size=1, max_size=128))
def test_drain_pty_returns_boot_output(payload: bytes) -> None:
    master, slave = pty.openpty()
    try:
        tty.setraw(slave)
        os.write(master, payload)
        drained = drain_pty_nonblocking(os.ttyname(slave), timeout=0.05)
        assert payload in drained or len(drained) >= len(payload)
    finally:
        os.close(master)
        os.close(slave)


def test_drain_pty_missing_device_returns_empty(tmp_path: Path) -> None:
    assert drain_pty_nonblocking(tmp_path / "absent", timeout=0.05) == b""
