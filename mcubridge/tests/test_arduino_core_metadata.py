from __future__ import annotations

from pathlib import Path

from dataclasses import replace
from hypothesis import given, strategies as st
import pytest

from tools.arduino_core_metadata import (
    ArduinoCoreMetadata,
    metadata_from_properties,
    metadata_header,
    read_metadata_json,
    resolve_core_metadata_from_core_dir,
    write_header,
    write_metadata_json,
)

MEGA_METADATA = ArduinoCoreMetadata(
    fqbn="arduino:avr:mega",
    mcu="atmega2560",
    frequency_hz=16_000_000,
    led_builtin=13,
    digital_pins=54,
    analog_inputs=16,
    spi_ss=53,
    spi_mosi=51,
    spi_miso=50,
    spi_sck=52,
    i2c_sda=20,
    i2c_scl=21,
)


def _core_files(tmp_path: Path, include_sck: bool = True) -> Path:
    variant = tmp_path / "variants" / "mega"
    inherited_variant = tmp_path / "variants" / "common"
    variant.mkdir(parents=True)
    inherited_variant.mkdir(parents=True)
    sck_macro = "#define PIN_SPI_SCK 52\n" if include_sck else ""
    (inherited_variant / "pins_arduino.h").write_text(
        "#define NUM_DIGITAL_PINS 54\n"
        "#define NUM_ANALOG_INPUTS 16\n"
        "#define PIN_SPI_SS 53\n"
        "#define PIN_SPI_MOSI 51\n"
        "#define PIN_SPI_MISO 50\n"
        f"{sck_macro}"
        "#define PIN_WIRE_SDA 20\n"
        "#define PIN_WIRE_SCL 21\n",
        encoding="utf-8",
    )
    (variant / "pins_arduino.h").write_text(
        '#include "../common/pins_arduino.h"\n#define LED_BUILTIN 13\n',
        encoding="utf-8",
    )
    properties = tmp_path / "mega.properties"
    properties.write_text(
        f"build.f_cpu=16000000L\nbuild.mcu=atmega2560\nbuild.variant.path={variant}\n",
        encoding="utf-8",
    )
    return properties


def test_metadata_resolves_inherited_variant_macros(tmp_path: Path) -> None:
    properties = _core_files(tmp_path)

    metadata = metadata_from_properties(
        "arduino:avr:mega",
        properties.read_text(encoding="utf-8"),
    )

    assert metadata == MEGA_METADATA


def test_metadata_rejects_missing_core_macro(tmp_path: Path) -> None:
    properties = _core_files(tmp_path, include_sck=False)

    with pytest.raises(ValueError, match="PIN_SPI_SCK"):
        metadata_from_properties(
            "arduino:avr:mega",
            properties.read_text(encoding="utf-8"),
        )


def test_header_is_generated_from_core_metadata(tmp_path: Path) -> None:
    header = tmp_path / "ArduinoCoreMetadata.h"
    expected = metadata_header(MEGA_METADATA)

    write_header(MEGA_METADATA, header)
    assert header.read_text(encoding="utf-8") == expected


def test_metadata_json_is_read_from_compiler_output(tmp_path: Path) -> None:
    metadata_file = tmp_path / "metadata.json"
    write_metadata_json(MEGA_METADATA, metadata_file)

    assert read_metadata_json(metadata_file) == MEGA_METADATA


def test_metadata_resolves_transitive_macro_definitions(tmp_path: Path) -> None:
    variant = tmp_path / "variants" / "mkr"
    variant.mkdir(parents=True)
    (variant / "pins_arduino.h").write_text(
        "#define NUM_DIGITAL_PINS (15u)\n"
        "#define NUM_ANALOG_INPUTS (7u)\n"
        "#define PIN_LED (6u)\n"
        "#define LED_BUILTIN PIN_LED\n"
        "#define PIN_SPI_SS (4u)\n"
        "#define PIN_SPI_MOSI (8u)\n"
        "#define PIN_SPI_MISO (10u)\n"
        "#define PIN_SPI_SCK (9u)\n"
        "#define PIN_WIRE_SDA (11u)\n"
        "#define PIN_WIRE_SCL (12u)\n",
        encoding="utf-8",
    )
    properties = f"build.f_cpu=48000000ul\nbuild.mcu=cortex-m0plus\nbuild.variant.path={variant}\n"

    metadata = metadata_from_properties("arduino:samd:mkrwifi1010", properties)
    assert metadata == ArduinoCoreMetadata(
        fqbn="arduino:samd:mkrwifi1010",
        mcu="cortex-m0plus",
        frequency_hz=48_000_000,
        led_builtin=6,
        digital_pins=15,
        analog_inputs=7,
        spi_ss=4,
        spi_mosi=8,
        spi_miso=10,
        spi_sck=9,
        i2c_sda=11,
        i2c_scl=12,
    )


def test_metadata_resolves_directly_from_core_dir(tmp_path: Path) -> None:
    _core_files(tmp_path)
    (tmp_path / "boards.txt").write_text(
        "mega.build.f_cpu=16000000L\n"
        "mega.build.variant=mega\n"
        "mega.menu.cpu.atmega2560=ATmega2560\n"
        "mega.menu.cpu.atmega2560.build.mcu=atmega2560\n",
        encoding="utf-8",
    )

    metadata = resolve_core_metadata_from_core_dir("arduino:avr:mega", tmp_path)
    assert metadata == MEGA_METADATA


@given(
    led_pin=st.integers(min_value=1, max_value=53),
    freq=st.integers(min_value=1_000_000, max_value=48_000_000),
)
def test_metadata_header_reflects_led_and_frequency(led_pin: int, freq: int) -> None:
    meta = replace(MEGA_METADATA, led_builtin=led_pin, frequency_hz=freq)
    hdr = metadata_header(meta)
    assert str(led_pin) in hdr
    assert str(freq) in hdr
