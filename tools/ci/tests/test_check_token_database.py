"""Tests for multi-target Pigweed tokenizer database validation."""

from __future__ import annotations

from pathlib import Path
import tempfile

from hypothesis import given, settings, strategies as st
import pytest

from tools.ci.check_token_database import read_entries


@settings(max_examples=20, deadline=None)
@given(
    t1=st.integers(min_value=1, max_value=0xFFFFFFFF),
    t2=st.integers(min_value=1, max_value=0xFFFFFFFF),
    msg1=st.from_regex(r"[A-Za-z0-9 ]{1,20}", fullmatch=True),
    msg2=st.from_regex(r"[A-Za-z0-9 ]{1,20}", fullmatch=True),
)
def test_directory_database_matches_multiple_firmware_csvs(t1: int, t2: int, msg1: str, msg2: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        bundled = tmp_path / "bundled"
        bundled.mkdir()
        mega = f'{t1:08x},          ,"","{msg1}"\n'
        samd = f'{t2:08x},          ,"","{msg2}"\n'
        (bundled / "mega.pw_tokenizer.csv").write_text(mega, encoding="utf-8")
        (bundled / "samd.pw_tokenizer.csv").write_text(samd, encoding="utf-8")

        mega_firmware = tmp_path / "mega.csv"
        samd_firmware = tmp_path / "samd.csv"
        mega_firmware.write_text(mega, encoding="utf-8")
        samd_firmware.write_text(samd, encoding="utf-8")

        assert read_entries([bundled]) == read_entries([mega_firmware, samd_firmware])


def test_directory_database_requires_token_csv_files(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    with pytest.raises(FileNotFoundError, match="No \\*\\.pw_tokenizer\\.csv files found"):
        read_entries([empty])
