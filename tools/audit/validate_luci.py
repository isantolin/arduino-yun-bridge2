#!/usr/bin/env python3
"""Validation script for OpenWrt LuCI JS components."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import esprima
import typer


def _validate_rpcd_acls(luci_dir: Path, repo_root: Path) -> int:
    errors = 0
    acl_dir = luci_dir / "root/usr/share/rpcd/acl.d"
    if not acl_dir.is_dir():
        return 0
    for acl_file in sorted(acl_dir.glob("*.json")):
        try:
            acl_data = json.loads(acl_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"  ✖ Failed to verify rpcd ACL {acl_file.relative_to(repo_root)}: {exc}\n")
            errors += 1
            continue
        for scope_name, scope_body in acl_data.items():
            if not isinstance(scope_body, dict):
                continue
            for perm_section in ("read", "write"):
                section = scope_body.get(perm_section)
                if isinstance(section, dict) and "file-exec" in section:
                    sys.stderr.write(
                        f"  ✖ {acl_file.relative_to(repo_root)} ({scope_name}.{perm_section}) "
                        'uses unsupported rpcd key "file-exec"; use "file" with ["exec"]\n'
                    )
                    errors += 1
    return errors


def _validate_topic_auth_parity(repo_root: Path, config_js: Path) -> int:
    proto_file = repo_root / "tools/protocol/config_schema.proto"
    if not (proto_file.exists() and config_js.exists()):
        return 0
    proto_text = proto_file.read_text(encoding="utf-8")
    match = re.search(r"message\s+TopicAuthorization\s*\{([^}]*)\}", proto_text, re.DOTALL)
    if not match:
        return 0
    expected_acl = {f"cloud_allow_{name}" for name in re.findall(r"\bbool\s+([a-z0-9_]+)\s*=", match.group(1))}
    actual_acl = set(re.findall(r"['\"](cloud_allow_[a-z0-9_]+)['\"]", config_js.read_text(encoding="utf-8")))
    missing_acl = sorted(expected_acl - actual_acl)
    extra_acl = sorted(actual_acl - expected_acl)
    errors = 0
    if missing_acl:
        sys.stderr.write(f"  ✖ config.js is missing TopicAuthorization options: {', '.join(missing_acl)}\n")
        errors += 1
    if extra_acl:
        sys.stderr.write(f"  ✖ config.js defines unknown TopicAuthorization options: {', '.join(extra_acl)}\n")
        errors += 1
    if errors == 0:
        sys.stdout.write(f"  ✔ config.js TopicAuthorization parity verified ({len(actual_acl)} ACL options)\n")
    return errors


def validate_luci_app(root_dir: Path | None = None) -> int:
    if root_dir is not None:
        repo_root = root_dir
    elif workspace := os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        repo_root = Path(workspace)
    else:
        repo_root = Path(__file__).resolve().parents[2]
    luci_dir = repo_root / "luci-app-mcubridge"

    if not luci_dir.exists():
        sys.stderr.write(f"Error: {luci_dir} does not exist\n")
        return 1

    errors = 0
    sys.stdout.write("[LuCI-JS] Validating JSON schema and menu definitions...\n")

    # 1. Validate JSON files
    json_files = list(luci_dir.glob("**/*.json"))
    if not json_files:
        sys.stderr.write("Error: No JSON files found in luci-app-mcubridge\n")
        return 1

    for jf in json_files:
        try:
            with Path(jf).open(encoding="utf-8") as f:
                data = json.load(f)
            sys.stdout.write(f"  ✔ {jf.relative_to(repo_root)} (valid JSON, {len(data)} entries)\n")
        except (OSError, json.JSONDecodeError) as e:
            sys.stderr.write(f"  ✖ {jf.relative_to(repo_root)}: {e}\n")
            errors += 1

    # 2. Validate JavaScript syntax
    sys.stdout.write("[LuCI-JS] Validating JavaScript views with syntax check...\n")
    js_files = list(luci_dir.glob("htdocs/luci-static/resources/view/**/*.js"))
    if not js_files:
        sys.stderr.write("Error: No JavaScript views found\n")
        return 1

    for js_file in js_files:
        try:
            content = js_file.read_text(encoding="utf-8")
            esprima.parseScript(f"(function() {{\n{content}\n}})", {"tolerant": False})
            sys.stdout.write(f"  ✔ {js_file.relative_to(repo_root)} (syntax OK)\n")
        except esprima.Error as exc:
            line_no = exc.lineNumber - 1 if exc.lineNumber > 1 else 1
            rel_file = js_file.relative_to(repo_root)
            sys.stderr.write(f"  ✖ {rel_file} (syntax error at line {line_no}, col {exc.column}): {exc.message}\n")
            errors += 1
        except OSError as exc:
            sys.stderr.write(f"  ✖ {js_file.relative_to(repo_root)} (read error): {exc}\n")
            errors += 1

    # 3. Check route correspondence between menu and views
    menu_file = luci_dir / "root/usr/share/luci/menu.d/luci-app-mcubridge.json"
    if menu_file.exists():
        with Path(menu_file).open(encoding="utf-8") as f:
            menu_data = json.load(f)
        for route, node in menu_data.items():
            action = node.get("action", {})
            if action.get("type") == "view":
                view_path = action.get("path")
                expected_js = luci_dir / "htdocs/luci-static/resources/view" / f"{view_path}.js"
                if expected_js.exists():
                    sys.stdout.write(f"  ✔ Route '{route}' -> {expected_js.name} mapped\n")
                else:
                    sys.stderr.write(f"  ✖ Route '{route}' missing view file {expected_js}\n")
                    errors += 1

    # 4. Validate SSoT schema default bindings in config.js
    schema_file = luci_dir / "htdocs/luci-static/resources/view/mcubridge/config_schema.json"
    config_js = luci_dir / "htdocs/luci-static/resources/view/mcubridge/config.js"
    if schema_file.exists() and config_js.exists():
        try:
            schema_data = json.loads(schema_file.read_text(encoding="utf-8"))
            schema_props = schema_data.get("properties", {})
            js_content = config_js.read_text(encoding="utf-8")
            refs = re.findall(r"applySchemaDefault\(\s*\w+\s*,\s*['\"]([^'\"]+)['\"]", js_content)
            if not refs:
                sys.stderr.write("  ✖ config.js does not contain any applySchemaDefault() calls\n")
                errors += 1
            else:
                missing_props = [ref for ref in refs if ref not in schema_props]
                if missing_props:
                    sys.stderr.write(
                        f"  ✖ config.js references missing schema properties: {', '.join(missing_props)}\n"
                    )
                    errors += 1
                else:
                    sys.stdout.write(
                        f"  ✔ config.js SSoT schema defaults verified "
                        f"({len(refs)} bindings aligned with config_schema.json)\n"
                    )
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"  ✖ Failed to verify config.js schema bindings: {exc}\n")
            errors += 1

    # 5. Validate rpcd ACL files do not use invalid "file-exec" key
    errors += _validate_rpcd_acls(luci_dir, repo_root)

    # 6. Validate TopicAuthorization cloud_allow_* parity in config.js against config_schema.proto
    errors += _validate_topic_auth_parity(repo_root, config_js)

    if errors == 0:
        sys.stdout.write("[LuCI-JS] All LuCI JS components valid and ready.\n")
        return 0

    sys.stderr.write(f"[LuCI-JS] Completed with {errors} error(s).\n")
    return 1


def validate_luci_rpc_endpoint(host: str, user: str = "root", password: str = "") -> int:
    """Validate active LuCI RPC endpoints on a live OpenWrt device via openwrt-luci-rpc."""
    import requests.exceptions
    from openwrt_luci_rpc import OpenWrtRpc
    from openwrt_luci_rpc.exceptions import (
        InvalidLuciLoginError,
        InvalidLuciTokenError,
        LuciConfigError,
        LuciRpcMethodNotFoundError,
        LuciRpcUnknownError,
        PageNotFoundError,
    )

    sys.stdout.write(f"[LuCI-RPC] Testing connection to LuCI RPC on {host}...\n")
    try:
        rpc = OpenWrtRpc(host, user, password)
        if rpc.is_logged_in():
            sys.stdout.write(f"  ✔ Connected to LuCI on {host}, authenticated successfully\n")
            return 0
        sys.stderr.write(f"  ✖ Failed to authenticate to LuCI on {host}\n")
        return 1
    except (
        InvalidLuciLoginError,
        InvalidLuciTokenError,
        LuciConfigError,
        LuciRpcMethodNotFoundError,
        LuciRpcUnknownError,
        PageNotFoundError,
        requests.exceptions.RequestException,
        OSError,
        ValueError,
    ) as exc:
        sys.stderr.write(f"  ✖ LuCI RPC connection failed: {exc}\n")
        return 1


app = typer.Typer(add_completion=False)


@app.command()
def main(
    rpc_host: str | None = typer.Option(None, "--rpc-host", description="Optional RPC host to validate"),
) -> None:
    exit_code = validate_luci_app()
    if rpc_host:
        rpc_res = validate_luci_rpc_endpoint(rpc_host)
        if rpc_res != 0:
            raise typer.Exit(code=rpc_res)
    if exit_code != 0:
        raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
