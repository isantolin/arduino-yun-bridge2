from __future__ import annotations

from hypothesis import given, strategies as st

from tools.emulation.emulation_runner import EmulationState
from tools.hardware.test_mega_physical_e2e import wait_for_log_marker


@given(marker=st.from_regex(r"[A-Z0-9_]{4,24}", fullmatch=True))
def test_physical_mega_runner_observes_detokenized_pw_log_marker(marker: str) -> None:
    state = EmulationState()
    with state.lock:
        state.output_lines.append(("daemon", f'MCU log log="{marker}"'))
    assert wait_for_log_marker(state, marker, timeout_seconds=0.01)


@given(marker=st.from_regex(r"[A-Z0-9_]{4,24}", fullmatch=True))
def test_physical_mega_runner_rejects_missing_pw_log_marker(marker: str) -> None:
    state = EmulationState()
    assert not wait_for_log_marker(state, marker, timeout_seconds=0.01)
