"""Tests for multi-target Pigweed tokenizer database validation."""

from __future__ import annotations

from pathlib import Path

from tools.ci.check_token_database import read_entries


def test_directory_database_matches_multiple_firmware_csvs(tmp_path: Path) -> None:
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    mega = '01020304,          ,"","Mega booted"\n'
    samd = '05060708,          ,"","SAMD booted"\n'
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

    try:
        read_entries([empty])
    except FileNotFoundError as exc:
        assert "No *.pw_tokenizer.csv files found" in str(exc)
    else:
        raise AssertionError("empty directory database must be rejected")