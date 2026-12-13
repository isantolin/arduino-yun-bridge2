from __future__ import annotations

from hypothesis import given, strategies as st
import pytest
import typer

from tools.emulation import hardware_harness


def test_hardware_harness_requires_core_led_pin_for_led_example() -> None:
    with pytest.raises(typer.BadParameter, match="--led-builtin-pin is required"):
        hardware_harness.run(test_name="led13_test.py")


@given(name=st.from_regex(r"[a-z0-9_]{1,12}_test\.py", fullmatch=True).filter(lambda s: "led" not in s))
def test_hardware_harness_does_not_require_led_pin_for_other_examples(name: str) -> None:
    assert hardware_harness.requires_led_builtin_pin(name) is False
