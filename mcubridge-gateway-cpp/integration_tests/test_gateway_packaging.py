"""Deterministic packaging, CLI contract, and hardening tests for mcubridge-gateway-cpp."""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
from pathlib import Path

from hypothesis import given, strategies as st
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = REPO_ROOT / "mcubridge-gateway-cpp"
GATEWAY_MAIN = GATEWAY_DIR / "src" / "gateway_main.cc"
BUILD_BAZEL = GATEWAY_DIR / "BUILD.bazel"
MODULE_BAZEL = REPO_ROOT / "MODULE.bazel"
SYSTEMD_UNIT = GATEWAY_DIR / "deploy" / "mcubridge-gateway.service"
ENV_EXAMPLE = GATEWAY_DIR / "deploy" / "mcubridge-gateway.env.example"
BUILD_APK_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-apk.yml"

BINARY = Path(
    os.environ.get(
        "MCUBRIDGE_GATEWAY_BINARY",
        REPO_ROOT / "bazel-bin/mcubridge-gateway-cpp/mcubridge-gateway-cpp",
    )
)


def _extract_cli_flags_from_source() -> set[str]:
    source = GATEWAY_MAIN.read_text(encoding="utf-8")
    flags = {f"--{name}" for name in re.findall(r'add_option\("--([a-z-]+)"', source)}
    assert flags, "Could not locate CLI11 add_option flags in gateway_main.cc"
    return flags


def _extract_default_port_from_source() -> str:
    source = GATEWAY_MAIN.read_text(encoding="utf-8")
    match = re.search(r'std::string\s+port\s*=\s*"(\d+)";', source)
    assert match is not None, "Could not locate default --port in gateway_main.cc"
    return match.group(1)


def test_bazel_defines_gateway_dist_and_oci_targets() -> None:
    content = BUILD_BAZEL.read_text(encoding="utf-8")
    assert 'name = "mcubridge-gateway-cpp"' in content
    assert 'name = "gateway_layer"' in content
    assert 'package_dir = "/usr/local/bin"' in content
    assert 'name = "gateway_deploy_layer"' in content
    assert "deploy/mcubridge-gateway.service" in content
    assert "deploy/mcubridge-gateway.env.example" in content
    assert 'package_dir = "/usr/local/share/mcubridge-gateway"' in content
    assert 'name = "gateway_dist_tar"' in content
    assert 'name = "mcubridge-gateway-image"' in content


def test_bazel_oci_image_is_hardened_musl_and_matches_cli() -> None:
    content = BUILD_BAZEL.read_text(encoding="utf-8")
    module_content = MODULE_BAZEL.read_text(encoding="utf-8")
    cli_flags = _extract_cli_flags_from_source()
    default_port = _extract_default_port_from_source()

    assert 'bazel_dep(name = "toolchains_musl"' in module_content
    assert 'user = "10001:10001"' in content
    assert f'exposed_ports = ["{default_port}/tcp"]' in content
    assert 'entrypoint = ["/usr/local/bin/mcubridge-gateway-cpp"]' in content
    assert 'name = "gateway_runtime_dirs"' in content
    assert not (GATEWAY_DIR / "Dockerfile").exists()

    for flag in cli_flags:
        assert f'"{flag}"' in content, f"oci_image cmd missing CLI flag {flag}"

    # OpenWrt APK workflow remains isolated from the standalone C++ gateway.
    apk_workflow = BUILD_APK_WORKFLOW.read_text(encoding="utf-8")
    assert "Dockerfile.apk-feed" in apk_workflow
    assert "COPY bin/ /usr/share/nginx/html/" in apk_workflow
    assert "mcubridge-gateway-cpp" not in apk_workflow


def test_systemd_unit_is_valid_hardened_and_matches_env_and_cli() -> None:
    raw = SYSTEMD_UNIT.read_text(encoding="utf-8")
    # Collapse backslash-continued lines for configparser and ExecStart inspection.
    unfolded = re.sub(r"\\\n\s*", " ", raw)

    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(unfolded)
    assert set(parser.sections()) == {"Unit", "Service", "Install"}

    service = parser["Service"]
    assert service["Type"] == "simple"
    assert service["User"] == "mcubridge"
    assert service["Group"] == "mcubridge"
    assert service["Restart"] == "on-failure"
    assert service["KillSignal"] == "SIGTERM"
    assert service["EnvironmentFile"] == "-/etc/mcubridge-gateway/env"
    assert service["StateDirectory"] == "mcubridge-gateway"
    assert service["StateDirectoryMode"] == "0700"
    assert service["NoNewPrivileges"] == "yes"
    assert service["ProtectSystem"] == "strict"
    assert service["ProtectHome"] == "yes"
    assert service["PrivateTmp"] == "yes"
    assert service["CapabilityBoundingSet"] == ""
    assert service["AmbientCapabilities"] == ""
    assert service["RestrictAddressFamilies"] == "AF_INET AF_INET6"
    assert service["ReadOnlyPaths"] == "/etc/mcubridge-gateway"
    assert service["MemoryDenyWriteExecute"] == "yes"

    exec_start = service["ExecStart"]
    assert exec_start.startswith("/usr/local/bin/mcubridge-gateway-cpp ")
    cli_flags = _extract_cli_flags_from_source()
    for flag in cli_flags:
        assert f"{flag} " in exec_start, f"systemd ExecStart missing CLI flag {flag}"

    # Every referenced environment variable must be quoted in ExecStart, defaulted in
    # [Service], and documented in mcubridge-gateway.env.example.
    referenced_vars = set(re.findall(r'"\$\{(MCUBRIDGE_GATEWAY_[A-Z0-9_]+)\}"', exec_start))
    unquoted_vars = set(re.findall(r"(?<!\")\$\{(MCUBRIDGE_GATEWAY_[A-Z0-9_]+)\}", exec_start))
    assert not unquoted_vars, f"Unquoted variables in ExecStart risk flag-shift on empty value: {unquoted_vars}"
    assert len(referenced_vars) == len(cli_flags)

    env_defaults = set(re.findall(r"^Environment=(MCUBRIDGE_GATEWAY_[A-Z0-9_]+)=", raw, re.MULTILINE))
    assert env_defaults == referenced_vars

    env_example_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    env_example_vars = set(re.findall(r"^(MCUBRIDGE_GATEWAY_[A-Z0-9_]+)=", env_example_text, re.MULTILINE))
    assert env_example_vars == referenced_vars
    default_port = _extract_default_port_from_source()
    assert f"MCUBRIDGE_GATEWAY_PORT={default_port}" in env_example_text
    assert f"Environment=MCUBRIDGE_GATEWAY_PORT={default_port}" in raw


def test_installed_binary_cli_help_and_usage_contract(tmp_path: Path) -> None:
    if not BINARY.is_file():
        pytest.skip(f"Gateway binary not found: {BINARY}")

    help_result = subprocess.run(
        [str(BINARY), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert help_result.returncode == 0
    assert help_result.stdout.startswith("usage: mcubridge-gateway-cpp ")
    for flag in _extract_cli_flags_from_source():
        assert flag in help_result.stdout

    missing_args = subprocess.run(
        [str(BINARY)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert missing_args.returncode == 2
    assert "usage: mcubridge-gateway-cpp " in missing_args.stderr

    systemd_analyze = shutil.which("systemd-analyze")
    if systemd_analyze is not None:
        staged_bin = tmp_path / "usr" / "local" / "bin" / "mcubridge-gateway-cpp"
        staged_bin.parent.mkdir(parents=True)
        shutil.copy2(BINARY, staged_bin)
        staged_unit = tmp_path / "etc" / "systemd" / "system" / "mcubridge-gateway.service"
        staged_unit.parent.mkdir(parents=True)
        shutil.copy2(SYSTEMD_UNIT, staged_unit)
        # Provide minimal implicit base targets/slices inside the isolated --root so
        # systemd-analyze verify validates our unit across both Ubuntu and Fedora systemd.
        sys_units = tmp_path / "usr" / "lib" / "systemd" / "system"
        sys_units.mkdir(parents=True)
        for target in (
            "sysinit.target",
            "basic.target",
            "shutdown.target",
            "network-online.target",
            "multi-user.target",
            "slices.target",
        ):
            (sys_units / target).write_text("[Unit]\nDescription=Test stub\n", encoding="utf-8")
        for slice_name in ("system.slice", "-.slice"):
            (sys_units / slice_name).write_text("[Unit]\nDescription=Test stub\n[Slice]\n", encoding="utf-8")
        verify = subprocess.run(
            [
                systemd_analyze,
                "verify",
                "--man=no",
                "--recursive-errors=no",
                f"--root={tmp_path}",
                "mcubridge-gateway.service",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert verify.returncode == 0, f"systemd-analyze verify failed:\n{verify.stdout}\n{verify.stderr}"
        assert verify.stderr.strip() == "", f"systemd-analyze verify reported warnings:\n{verify.stderr}"


@given(flag=st.sampled_from(sorted(_extract_cli_flags_from_source())))
def test_gateway_cli_flags_are_valid_long_options(flag: str) -> None:
    assert flag.startswith("--")
    assert len(flag) > 3
