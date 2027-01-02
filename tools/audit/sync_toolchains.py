#!/usr/bin/env python3
"""Synchronize pinned external CI toolchains from the central TOML manifest."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path
from typing import Any, cast


def update_toolchain_files(root: Path, manifest_path: Path, *, dry_run: bool = False) -> bool:
    """Write manifest-owned version pins and checksums into installer files."""
    manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    raw_toolchains = manifest.get("toolchain", {})
    if not isinstance(raw_toolchains, dict):
        raise ValueError("Manifest [toolchain] must be a table")
    toolchains = cast(dict[str, Any], raw_toolchains)

    def get(section: str, key: str) -> str:
        raw_entry = toolchains.get(section, {})
        value = cast(dict[str, Any], raw_entry).get(key) if isinstance(raw_entry, dict) else None
        if not isinstance(value, str) or not value:
            raise ValueError(f"Missing [toolchain.{section}].{key}")
        return value

    targets: list[tuple[Path, str | None, dict[str, str]]] = [
        (root / ".bazelversion", get("bazel", "version") + "\n", {}),
    ]

    bazelisk_version = get("bazelisk", "version")
    workflow_dir = root / ".github" / "workflows"
    if workflow_dir.is_dir():
        bazelisk_line = "          bazelisk-version: " + bazelisk_version
        for workflow in sorted(workflow_dir.glob("*.yml")):
            content = workflow.read_text(encoding="utf-8")
            if any(line.startswith("          bazelisk-version:") for line in content.splitlines()):
                targets.append((workflow, None, {"          bazelisk-version:": bazelisk_line}))

    setup_bazel_action = root / ".github" / "actions" / "setup-bazel" / "action.yml"
    if setup_bazel_action.is_file():
        action_lines = setup_bazel_action.read_text(encoding="utf-8").splitlines(keepends=True)
        in_bazelisk_input = False
        updated_action_lines = list(action_lines)
        for index, line in enumerate(action_lines):
            if line.startswith("  bazelisk-version:"):
                in_bazelisk_input = True
            elif in_bazelisk_input and line.startswith("    default:"):
                newline = "\n" if line.endswith("\n") else ""
                updated_action_lines[index] = f"    default: '{bazelisk_version}'{newline}"
                in_bazelisk_input = False
                break
            elif in_bazelisk_input and line.startswith("  ") and not line.startswith("    "):
                in_bazelisk_input = False
        targets.append((setup_bazel_action, "".join(updated_action_lines), {}))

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
                matches = [index for index, line in enumerate(lines) if line.startswith(prefix)]
                multiple_allowed = prefix == "          bazelisk-version:"
                if not matches or (len(matches) != 1 and not multiple_allowed):
                    raise ValueError(f"Expected one or more {prefix!r} pins in {path}, found {len(matches)}")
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
    parser.add_argument("--check", action="store_true", help="fail if toolchain pins are stale")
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
