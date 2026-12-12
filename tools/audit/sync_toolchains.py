#!/usr/bin/env python3
"""Synchronize pinned external CI toolchains from the central TOML manifest."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path


def update_toolchain_files(
    root: Path, manifest_path: Path, *, dry_run: bool = False
) -> bool:
    """Write manifest-owned version pins and checksums into installer files."""
    manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    toolchains = manifest.get("toolchain", {})
    if not isinstance(toolchains, dict):
        raise ValueError("Manifest [toolchain] must be a table")

    def get(section: str, key: str) -> str:
        entry = toolchains.get(section, {})
        value = entry.get(key) if isinstance(entry, dict) else None
        if not isinstance(value, str) or not value:
            raise ValueError(f"Missing [toolchain.{section}].{key}")
        return value

    esp32_line = (
        'ESP32_CORE_VERSION="$' + "{ESP32_CORE_VERSION:-"
        + get("esp32_core", "version") + '}' + '"'
    )
    targets: list[tuple[Path, str | None, dict[str, str]]] = [
        (root / ".bazelversion", get("bazel", "version") + "\n", {}),
        (
            root / ".github/actions/setup-buf/action.yml",
            None,
            {"    default: ": '    default: "' + get("buf", "version") + '"'},
        ),
        (
            root / "tools/ci/install_arduino_cli.sh",
            None,
            {
                "readonly VERSION=": (
                    'readonly VERSION="' + get("arduino_cli", "version") + '"'
                ),
                "readonly SHA256=": (
                    'readonly SHA256="' + get("arduino_cli", "sha256") + '"'
                ),
            },
        ),
        (
            root / "tools/ci/install_espressif_core.sh",
            None,
            {"ESP32_CORE_VERSION=": esp32_line},
        ),
        (
            root / "tools/ci/install_bloaty.sh",
            None,
            {
                "readonly BLOATY_TAG=": (
                    'readonly BLOATY_TAG="' + get("bloaty", "tag") + '"'
                ),
                "readonly SHA256=": (
                    'readonly SHA256="' + get("bloaty", "sha256") + '"'
                ),
            },
        ),
    ]

    workflow_dir = root / ".github" / "workflows"
    if workflow_dir.is_dir():
        bazelisk_line = '          bazelisk-version: ' + get("bazelisk", "version")
        for workflow in sorted(workflow_dir.glob("*.yml")):
            content = workflow.read_text(encoding="utf-8")
            if any(
                line.startswith("          bazelisk-version:")
                for line in content.splitlines()
            ):
                targets.append(
                    (workflow, None, {"          bazelisk-version:": bazelisk_line})
                )

    changed = False
    for path, replacement, line_updates in targets:
        if not path.is_file():
            continue
        original = path.read_text(encoding="utf-8")
        if replacement is not None:
            updated = replacement
        else:
            lines = original.splitlines(keepends=True)
            for prefix, new_line in line_updates.items():
                matches = [
                    index for index, line in enumerate(lines) if line.startswith(prefix)
                ]
                multiple_allowed = prefix == "          bazelisk-version:"
                if not matches or (len(matches) != 1 and not multiple_allowed):
                    raise ValueError(
                        f"Expected one or more {prefix!r} pins in {path}, found {len(matches)}"
                    )
                for index in matches:
                    newline = "\n" if lines[index].endswith("\n") else ""
                    lines[index] = new_line + newline
            updated = "".join(lines)
        if updated == original:
            continue
        changed = True
        if not dry_run:
            path.write_text(updated, encoding="utf-8")
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="fail if toolchain pins are stale"
    )
    args = parser.parse_args()
    repository_root = Path(__file__).resolve().parents[2]
    changed = update_toolchain_files(
        repository_root,
        repository_root / "requirements/runtime.toml",
        dry_run=args.check,
    )
    if args.check and changed:
        print("CI toolchain pins are stale; synchronize them from runtime.toml.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
