"""Automated dead code detection test using Vulture. [SIL-2]"""

from __future__ import annotations

from pathlib import Path

from hypothesis import given, settings, strategies as st
import pytest
import vulture

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.timeout(180)
@pytest.mark.xdist_group("repo_audit")
def test_vulture_zero_dead_code_in_production() -> None:
    """Verify zero dead code in production modules at >= 80% confidence."""
    v = vulture.Vulture()
    targets = [
        str(ROOT / "mcubridge" / "mcubridge"),
        str(ROOT / "mcubridge-client-examples" / "mcubridge_client"),
    ]
    excludes = ["*_pb2.py", "*_pb2.pyi", "*_grpc.py", "openwrt-sdk", ".tox", ".tmp_tests"]
    v.scavenge(targets, exclude=excludes)
    unused = v.get_unused_code(min_confidence=80)
    messages = [f"{item.filename}:{item.first_lineno}: {item.message}" for item in unused]
    assert unused == [], "Dead code detected by Vulture:\n" + "\n".join(messages)


@settings(max_examples=20)
@given(
    fn_name=st.from_regex(r"_dead_[a-z]{3,12}", fullmatch=True),
    val=st.integers(min_value=0, max_value=1000),
)
def test_vulture_detects_dead_code_positively(fn_name: str, val: int) -> None:
    """Positive test: verify Vulture detects dead functions when present."""
    v = vulture.Vulture()
    code = (
        f"def {fn_name}():\n"
        f"    return {val}\n\n"
        "def _active_worker():\n"
        "    return 200\n\n"
        "result = _active_worker()\n"
    )
    v.scan(code, filename="synthetic_test.py")
    unused = v.get_unused_code(min_confidence=60)
    messages = [item.message for item in unused]
    assert any(f"unused function '{fn_name}'" in m for m in messages)
