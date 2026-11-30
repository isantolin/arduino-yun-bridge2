from __future__ import annotations

from tools.emulation.emulation_runner import EmulationState
from tools.hardware.test_mega_physical_e2e import wait_for_log_marker


def test_physical_mega_runner_observes_detokenized_pw_log_marker() -> None:
    state = EmulationState()
    with state.lock:
        state.output_lines.append(("daemon", 'MCU log log="PHYSICAL_MEGA_PW_LOG_ACCEPTANCE"'))
    assert wait_for_log_marker(state, "PHYSICAL_MEGA_PW_LOG_ACCEPTANCE", timeout_seconds=0.01)


def test_physical_mega_runner_rejects_missing_pw_log_marker() -> None:
    state = EmulationState()
    assert not wait_for_log_marker(state, "PHYSICAL_MEGA_PW_LOG_ACCEPTANCE", timeout_seconds=0.01)
