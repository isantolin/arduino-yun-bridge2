#!/usr/bin/env python3
"""Generate derived dependency files from the runtime manifest."""

from __future__ import annotations

import importlib.metadata
import json
import re
import sys
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, NotRequired, TypedDict, cast

import httpx
import tenacity
import typer
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parents[2]
VERSION_PATH = ROOT / "VERSION"
ECOSYSTEM_VERSION = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.exists() else "2.8.8"
USER_AGENT = f"McuBridge-DepsSync/{ECOSYSTEM_VERSION}"
MANIFEST_PATH = ROOT / "requirements" / "runtime.toml"
REQUIREMENTS_PATH = ROOT / "requirements" / "runtime.txt"
DEV_REQUIREMENTS_PATH = ROOT / "requirements" / "dev.txt"
BOOTSTRAP_REQUIREMENTS_PATH = ROOT / "requirements" / "bootstrap.txt"
SDK_BUILD_REQUIREMENTS_PATH = ROOT / "requirements" / "sdk-build.txt"
PYPROJECT_PATH = ROOT / "pyproject.toml"
MAKEFILE_PATH = ROOT / "mcubridge" / "Makefile"
FEEDS_DIR = ROOT / "feeds"
TOX_PATH = ROOT / "tox.ini"
ARDUINO_INSTALL_SCRIPT_PATH = ROOT / "mcubridge-library-arduino" / "tools" / "install.sh"

VERSION_TARGETS: tuple[tuple[str, str, str, int], ...] = (
    ("pyproject.toml", r'version\s*=\s*"[^"]+"', 'version = "{version}"', 1),
    ("mcubridge/mcubridge/__init__.py", r'__version__\s*=\s*"[^"]+"', '__version__ = "{version}"', 1),
    ("mcubridge/Makefile", r"PKG_VERSION:=[^\n]+", "PKG_VERSION:={version}", 0),
    ("luci-app-mcubridge/Makefile", r"PKG_VERSION:=[^\n]+", "PKG_VERSION:={version}", 0),
    ("mcubridge-library-arduino/library.properties", r"version=[^\n]+", "version={version}", 0),
    ("MODULE.bazel", r'(module\([^)]*?\bversion\s*=\s*)"[^"]+"', r'\g<1>"{version}"', 1),
)

BLOCK_START = "# AUTO-GENERATED RUNTIME DEPENDS BEGIN"
BLOCK_END = "# AUTO-GENERATED RUNTIME DEPENDS END"
CPP_BLOCK_START = "# --- [AUTO-GENERATED C++ DEPENDENCIES BEGIN] ---"
CPP_BLOCK_END = "# --- [AUTO-GENERATED C++ DEPENDENCIES END] ---"

SYSTEM_ONLY_PACKAGES = {"uci", "ubus"}
BUILD_ONLY_PACKAGES = {"jinja2", "xxd", "black"}
BCR_IGNORED_MODULES = {"pigweed", "avr_pigweed_port", "avr_libstdcpp"}
# Pigweed 247492d08e49 pins its Python plugin runtime to protobuf 7.36.2.
# Protobuf Bzlmod 37.0 generates Python code requiring runtime 7.37.0, so
# this module stays on 36.2 until the upstream Pigweed lock advances.
BCR_COMPATIBILITY_PINS = {
    "protobuf": (
        "36.2",
        "Pigweed 247492d08e49 pins Python protobuf 7.36.2; Bzlmod 37.0 generates 7.37.0 codegen",
    ),
    "aspect_bazel_lib": (
        "2.21.1",
        "rules_oci copy_to_directory requires the matching config-file Starlark helper and toolchain binary",
    ),
}


class ManifestError(RuntimeError):
    """Raised when the manifest file is missing or malformed."""


class DepEntry(TypedDict):
    name: str
    openwrt: str
    pip: str
    bazel: NotRequired[bool]
    check_latest: bool
    gateway: bool
    edge: bool


class _CppDepEntry(TypedDict):
    name: str
    github: str
    ref_type: str
    version: str
    check_latest: bool
    check_file: str
    sha256: str
    rationale: str
    target_dir: str
    files: list[str]


class DevDepEntry(TypedDict):
    name: str
    pip: str
    bazel: NotRequired[bool]
    rationale: str
    check_latest: bool
    openwrt: NotRequired[str]
    bootstrap: NotRequired[bool]
    sdk_build: NotRequired[bool]


@dataclass(slots=True, frozen=True)
class ManifestData:
    runtime: list[DepEntry]
    cpp: list[_CppDepEntry]
    dev: list[DevDepEntry]


def load_manifest() -> ManifestData:
    if not MANIFEST_PATH.exists():
        raise ManifestError(f"Missing manifest: {MANIFEST_PATH}")
    try:
        with MANIFEST_PATH.open("rb") as manifest_file:
            data = tomllib.load(manifest_file)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"Malformed manifest: {MANIFEST_PATH}: {exc}") from exc

    entries = data.get("dependency")
    if not entries:
        raise ManifestError("Manifest must declare at least one dependency")

    normalized_runtime = [
        DepEntry(
            name=entry.get("name") or entry.get("openwrt", "").strip() or "(unnamed)",
            openwrt=entry.get("openwrt", "").strip(),
            bootstrap=bool(entry.get("bootstrap", False)),
            pip=entry.get("pip", "").strip(),
            bazel=bool(entry.get("bazel", True)),
            check_latest=bool(entry.get("check_latest", True)),
            gateway=bool(entry.get("gateway", False)),
            edge=bool(entry.get("edge", True)),
        )
        for entry in entries
    ]

    normalized_cpp: list[_CppDepEntry] = []
    for entry in data.get("cpp_dependency", []):
        raw_files = entry.get("files", [])
        if not isinstance(raw_files, list):
            raise ManifestError(f"Invalid files list for C++ dependency: {entry.get('name', '(unnamed)')}")
        files: list[str] = []
        for file_name in cast(list[object], raw_files):
            if not isinstance(file_name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", file_name):
                raise ManifestError(f"Invalid files list for C++ dependency: {entry.get('name', '(unnamed)')}")
            files.append(file_name)
        normalized_cpp.append(
            _CppDepEntry(
                name=entry.get("name", "").strip(),
                github=entry.get("github", "").strip(),
                ref_type=entry.get("ref_type", "tags").strip(),
                version=entry.get("version", "").strip(),
                check_latest=bool(entry.get("check_latest", True)),
                check_file=entry.get("check_file", "").strip(),
                sha256=entry.get("sha256", "").strip().lower(),
                rationale=entry.get("rationale", "").strip(),
                target_dir=entry.get("target_dir", "").strip(),
                files=files,
            )
        )
        if normalized_cpp[-1]["sha256"] and not re.fullmatch(r"[0-9a-f]{64}", normalized_cpp[-1]["sha256"]):
            raise ManifestError(f"Invalid SHA-256 digest for C++ dependency: {normalized_cpp[-1]['name']}")

    normalized_dev = [
        DevDepEntry(
            name=entry.get("name", "").strip(),
            pip=entry.get("pip", "").strip(),
            bazel=bool(entry.get("bazel", True)),
            rationale=entry.get("rationale", "").strip(),
            check_latest=bool(entry.get("check_latest", True)),
            openwrt=entry.get("openwrt", "").strip(),
            bootstrap=bool(entry.get("bootstrap", False)),
            sdk_build=bool(entry.get("sdk_build", False)),
        )
        for entry in data.get("dev_dependency", [])
    ]
    cpp_names = [entry["name"] for entry in normalized_cpp]
    duplicate_cpp_names = sorted(name for name in set(cpp_names) if cpp_names.count(name) > 1)
    if duplicate_cpp_names:
        raise ManifestError(
            "Duplicate C++ dependency names: " + ", ".join(duplicate_cpp_names)
        )

    return ManifestData(runtime=normalized_runtime, cpp=normalized_cpp, dev=normalized_dev)


def collect_pip_specs(deps: Sequence[DepEntry], *, gateway: bool = False) -> list[str]:
    specs = {
        dep["pip"]
        for dep in deps
        if dep.get("pip") and dep["name"] not in BUILD_ONLY_PACKAGES and (gateway or dep.get("edge", True))
    }
    return sorted(s for s in specs if not any(s.startswith(p) for p in SYSTEM_ONLY_PACKAGES))


def collect_bazel_pip_specs(deps: Sequence[DepEntry], dev_deps: Sequence[DevDepEntry]) -> list[str]:
    """Return manifest-declared pip dependencies selected for Bazel."""
    return sorted({dep["pip"] for dep in (*deps, *dev_deps) if dep.get("pip") and dep.get("bazel", True)})


def collect_openwrt_packages(deps: Sequence[DepEntry], *, edge_only: bool = False) -> list[str]:
    return [
        dep["openwrt"]
        for dep in deps
        if dep.get("openwrt") and dep["name"] not in BUILD_ONLY_PACKAGES and (not edge_only or dep.get("edge", True))
    ]


def _write_if_changed(path: Path, content: str, *, dry_run: bool = False) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    if not dry_run:
        path.write_text(content, encoding="utf-8")
    return True


def sync_metadata(
    version: str = ECOSYSTEM_VERSION,
    repo_root: Path = ROOT,
    *,
    dry_run: bool = False,
) -> list[Path]:
    """Synchronize package metadata versions from VERSION using packaging.version.Version."""
    try:
        Version(version)
    except InvalidVersion as exc:
        raise ValueError(f"Invalid ecosystem version: {version!r}") from exc

    changed: list[Path] = []
    for relative_path, pattern, replacement, count in VERSION_TARGETS:
        target = repo_root / relative_path
        if not target.is_file():
            continue
        original = target.read_text(encoding="utf-8")
        updated, matches = re.subn(pattern, replacement.format(version=version), original, count=count)
        if matches == 0:
            raise RuntimeError(f"Could not find version metadata to update in {target}")
        if _write_if_changed(target, updated, dry_run=dry_run):
            changed.append(target)
    return changed


def write_requirements(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    lines = ["# Generated from requirements/runtime.toml; do not edit.", *collect_pip_specs(deps)]
    return _write_if_changed(REQUIREMENTS_PATH, "\n".join(lines) + "\n", dry_run=dry_run)


def update_pyproject(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    if not PYPROJECT_PATH.exists():
        return False
    content = PYPROJECT_PATH.read_text(encoding="utf-8")
    body = "\n".join(f'    "{spec}",' for spec in collect_pip_specs(deps))
    new_content = re.sub(r"(?ms)^dependencies = \[\n.*?\n\]", f"dependencies = [\n{body}\n]", content, count=1)
    return _write_if_changed(PYPROJECT_PATH, new_content, dry_run=dry_run)


def format_openwrt_lines(tokens: Sequence[str]) -> list[str]:
    return [f"\t\t+{token}" + (" \\" if i < len(tokens) - 1 else "") for i, token in enumerate(tokens)]


def _replace_marked_block(content: str, start_marker: str, end_marker: str, rendered_block: str) -> str:
    pattern = rf"(?ms)^([ \t]*{re.escape(start_marker)}\n).*?(^[ \t]*{re.escape(end_marker)})"
    return re.sub(pattern, lambda m: f"{m.group(1)}{rendered_block}\n{m.group(2)}", content, count=1)


def _update_makefile(
    path: Path,
    deps: Sequence[DepEntry],
    *,
    edge_only: bool = False,
    dry_run: bool = False,
    label: str = "Makefile",
) -> bool:
    makefile_text = path.read_text(encoding="utf-8")
    if BLOCK_START not in makefile_text or BLOCK_END not in makefile_text:
        raise ManifestError(f"{label} is missing dependency markers; cannot inject dependencies")
    tokens = collect_openwrt_packages(deps, edge_only=edge_only)
    block_lines = ["\tDEPENDS+= \\", *format_openwrt_lines(tokens)] if tokens else ["\tDEPENDS+="]
    new_text = _replace_marked_block(makefile_text, BLOCK_START, BLOCK_END, "\n".join(block_lines))
    return _write_if_changed(path, new_text, dry_run=dry_run)


def update_makefile(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    return _update_makefile(MAKEFILE_PATH, deps, edge_only=True, dry_run=dry_run)


def update_cpp_install_script(cpp_deps: Sequence[_CppDepEntry], *, dry_run: bool = False) -> bool:
    """Synchronize C++ dependency versions into Arduino install.sh script."""
    if not ARDUINO_INSTALL_SCRIPT_PATH.exists():
        return False
    content = ARDUINO_INSTALL_SCRIPT_PATH.read_text(encoding="utf-8")
    if CPP_BLOCK_START not in content or CPP_BLOCK_END not in content:
        return False

    var_map = {
        "wolfssl": "WOLFSSL_VERSION",
        "flashstorage_samd": "FLASH_STORAGE_VERSION",
    }
    # Archives downloaded as release zips must carry a pinned digest.
    sha_map = {
        "wolfssl": "WOLFSSL_SHA256",
        "flashstorage_samd": "FLASH_STORAGE_SHA256",
    }
    lines: list[str] = []
    for dep in cpp_deps:
        var_name = var_map.get(dep["name"])
        if not var_name:
            continue
        val = f"{dep['ref_type']}/{dep['version']}" if dep["ref_type"] == "heads" else dep["version"]
        lines.append(f'{var_name}="{val}"')
        if dep["name"] in sha_map:
            if not dep["sha256"]:
                raise ManifestError(f"{dep['name']} must have a pinned SHA-256 archive digest")
            lines.append(f'{sha_map[dep["name"]]}="{dep["sha256"]}"')

    new_content = _replace_marked_block(content, CPP_BLOCK_START, CPP_BLOCK_END, "\n".join(lines))
    changed = _write_if_changed(ARDUINO_INSTALL_SCRIPT_PATH, new_content, dry_run=dry_run)
    if not dry_run:
        ARDUINO_INSTALL_SCRIPT_PATH.chmod(0o755)
    return changed


def write_dev_requirements(
    dev_deps: Sequence[DevDepEntry],
    runtime_deps: Sequence[DepEntry] = (),
    *,
    dry_run: bool = False,
) -> bool:
    """Render all development and CI Python tools from runtime.toml."""
    specs = {
        dep["pip"]
        for dep in dev_deps
        if dep.get("pip")
    }
    specs.update(
        dep["pip"]
        for dep in runtime_deps
        if dep.get("pip") and dep["name"] in BUILD_ONLY_PACKAGES
    )
    lines = [
        "# Generated from requirements/runtime.toml; do not edit.",
        *sorted(specs, key=str.lower),
        "",
    ]
    return _write_if_changed(DEV_REQUIREMENTS_PATH, "\n".join(lines), dry_run=dry_run)



def write_bootstrap_requirements(dev_deps: Sequence[DevDepEntry], *, dry_run: bool = False) -> bool:
    """Render the minimal CI bootstrap tools selected in runtime.toml."""
    specs = {
        dep["pip"]
        for dep in dev_deps
        if dep.get("pip") and dep.get("bootstrap", False)
    }
    lines = [
        "# Generated from requirements/runtime.toml; do not edit.",
        *sorted(specs, key=str.lower),
        "",
    ]
    return _write_if_changed(BOOTSTRAP_REQUIREMENTS_PATH, "\\n".join(lines), dry_run=dry_run)


def write_sdk_build_requirements(dev_deps: Sequence[DevDepEntry], *, dry_run: bool = False) -> bool:
    """Render pinned packages injected into the OpenWrt SDK host Python."""
    specs = {
        dep["pip"]
        for dep in dev_deps
        if dep.get("pip") and dep.get("sdk_build", False)
    }
    lines = [
        "# Generated from requirements/runtime.toml; do not edit.",
        *sorted(specs, key=str.lower),
        "",
    ]
    return _write_if_changed(SDK_BUILD_REQUIREMENTS_PATH, "\\n".join(lines), dry_run=dry_run)


def update_tox_dev_deps(
    dev_deps: Sequence[DevDepEntry],
    runtime_deps: Sequence[DepEntry] = (),
    *,
    dry_run: bool = False,
) -> bool:
    """Make tox consume generated runtime/dev requirements; keep no package pins in tox.ini."""
    if not TOX_PATH.exists():
        return False
    content = TOX_PATH.read_text(encoding="utf-8")
    sections = re.split(r"(?=^\[)", content, flags=re.MULTILINE)
    rendered: list[str] = []
    for index, section in enumerate(sections):
        if not section.strip():
            rendered.append(section)
            continue
        if section.startswith("[testenv]"):
            section = re.sub(
                r"(?ms)^deps\s*=.*?(?=^\[|\Z)",
                "deps =\n    -r requirements/runtime.txt\n    -r requirements/dev.txt\n",
                section,
                count=1,
            )
        elif section.startswith("[testenv:"):
            section = re.sub(r"(?ms)^deps\s*=.*?(?=^[^\s#].*?=|^\[|\Z)", "", section, count=1)
        rendered.append(section)
    return _write_if_changed(TOX_PATH, "".join(rendered), dry_run=dry_run)


def _parse_pip_spec(spec: str) -> tuple[str, str]:
    """Extract (package_name, pinned_version) from a pip spec using packaging.Requirement."""
    if not spec:
        return "", ""
    try:
        req = Requirement(spec)
        pinned = next((s.version for s in req.specifier if s.operator in ("==", "===")), "")
        return req.name, pinned
    except (InvalidRequirement, ValueError):
        if "==" not in spec:
            return spec, ""
        name_part, version = spec.split("==", 1)
        return name_part.split("[")[0].strip(), version.strip()


def fetch_url_with_retry(
    url: str, headers: dict[str, str] | None = None, timeout: float = 10.0, attempts: int = 3
) -> httpx.Response:
    """Fetch URL contents with exponential backoff using tenacity and HTTPX."""
    retryer = tenacity.Retrying(
        stop=tenacity.stop_after_attempt(attempts),
        wait=tenacity.wait_exponential(multiplier=0.5, min=0.5, max=4.0),
        retry=tenacity.retry_if_exception_type((httpx.HTTPError, TimeoutError, OSError)),
        reraise=True,
    )
    return retryer(httpx.get, url, headers=headers, timeout=timeout)


def get_pigweed_constraints(pigweed_version: str = "") -> dict[str, Requirement]:
    """Extract authoritative package requirements dynamically from Pigweed metadata without hardcoding."""
    constraints: dict[str, Requirement] = {}
    req_list: list[str] | None = None

    try:
        req_list = importlib.metadata.requires("pigweed")
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError):
        req_list = None

    if not req_list and pigweed_version:
        try:
            resp = fetch_url_with_retry(f"https://pypi.org/pypi/pigweed/{pigweed_version}/json")
            req_list = resp.json().get("info", {}).get("requires_dist")
        except (httpx.HTTPError, ValueError, KeyError, OSError, tenacity.RetryError) as exc:
            sys.stderr.write(f"[WARN] Failed fetching PyPI metadata for pigweed=={pigweed_version}: {exc}\n")

    if req_list:
        for req_str in req_list:
            try:
                req = Requirement(req_str)
                if req.marker and not req.marker.evaluate():
                    continue
                if req.specifier:
                    constraints[req.name.lower()] = req
            except (InvalidRequirement, ValueError):
                continue
    return constraints


def fetch_latest_version(
    package_name: str,
    *,
    include_prerelease: bool = False,
    specifier: Any | None = None,
) -> str | None:
    """Query PyPI JSON API for the latest release version, optionally constrained by specifier."""
    try:
        resp = fetch_url_with_retry(f"https://pypi.org/pypi/{package_name}/json", headers={"User-Agent": USER_AGENT})
        raw_data: object = resp.json()
        if not isinstance(raw_data, dict):
            return None
        data = cast(dict[str, object], raw_data)
        raw_releases = data.get("releases", {})
        releases = cast(dict[str, list[dict[str, object]]], raw_releases) if isinstance(raw_releases, dict) else {}
        if releases:
            parsed: list[Version] = []
            for v_str, files in releases.items():
                # A release is installable only while at least one artifact is
                # not yanked. Never select a yanked top version.
                if not files or all(file_info.get("yanked", False) for file_info in files):
                    continue
                try:
                    v = Version(v_str)
                    if (include_prerelease or not v.is_prerelease) and (specifier is None or specifier.contains(v)):
                        parsed.append(v)
                except (InvalidVersion, ValueError) as exc:
                    sys.stderr.write(f"[DEBUG] Skipping unparseable version string '{v_str}': {exc}\n")
            if parsed:
                return str(max(parsed))
        # Do not fall back to info.version unless PyPI exposes an installable,
        # non-yanked artifact for it.
        raw_info = data.get("info", {})
        info = cast(dict[str, object], raw_info) if isinstance(raw_info, dict) else {}
        info_version = info.get("version")
        if not isinstance(info_version, str):
            info_version = ""
        info_files = releases.get(info_version, [])
        if info_version and info_files and any(not item.get("yanked", False) for item in info_files):
            try:
                info_parsed = Version(info_version)
                if (include_prerelease or not info_parsed.is_prerelease) and (
                    specifier is None or specifier.contains(info_parsed)
                ):
                    return info_version
            except (InvalidVersion, ValueError):
                return None
        return None
    except (httpx.HTTPError, ValueError, KeyError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[WARN] Failed fetching latest version for {package_name}: {exc}\n")
        return None


def fetch_pypi_sdist_hash(package_name: str, version: str) -> str | None:
    """Fetch SHA-256 hash of the sdist package from PyPI JSON API."""
    try:
        resp = fetch_url_with_retry(
            f"https://pypi.org/pypi/{package_name}/{version}/json", headers={"User-Agent": USER_AGENT}
        )
        for file_info in resp.json().get("urls", []):
            if file_info.get("packagetype") == "sdist" and not file_info.get("yanked", False):
                return str(file_info.get("digests", {}).get("sha256") or "")
        return None
    except (httpx.HTTPError, ValueError, KeyError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[WARN] Failed fetching sdist hash for {package_name}=={version}: {exc}\n")
        return None


def _fetch_github_latest_version(repo: str) -> str | None:
    """Query GitHub API for latest release or tag using HTTPX."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github.v3+json"}
    try:
        latest_url = f"https://api.github.com/repos/{repo}/releases/latest"
        resp = fetch_url_with_retry(latest_url, headers=headers, timeout=8.0)
        tag: Any = cast(dict[str, Any], resp.json()).get("tag_name")
        if tag is not None:
            return str(tag)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[DEBUG] GitHub latest release failed for {repo} ({exc}), falling back to tags...\n")
        try:
            tag_resp = fetch_url_with_retry(f"https://api.github.com/repos/{repo}/tags", headers=headers, timeout=8.0)
            tags_data = cast(list[dict[str, Any]], tag_resp.json())
            if tags_data and "name" in tags_data[0]:
                return str(tags_data[0]["name"])
        except (httpx.HTTPError, ValueError, KeyError, IndexError, tenacity.RetryError) as tag_exc:
            sys.stderr.write(f"[WARN] GitHub tags query failed for {repo}: {tag_exc}\n")
    return None


def _is_version_newer(pinned: str, latest: str) -> bool:
    try:
        return Version(latest) > Version(pinned)
    except (InvalidVersion, TypeError):
        return latest != pinned


def _bcr_version(version: str) -> Version:
    """Parse BCR versions, treating BCR build suffixes as PEP 440 local versions."""
    return Version(version.replace(".bcr.", "+bcr."))


def fetch_bcr_latest_version(module_name: str) -> str | None:
    """Return the newest stable, non-yanked version registered in the Bazel Central Registry."""
    try:
        response = fetch_url_with_retry(
            f"https://bcr.bazel.build/modules/{module_name}/metadata.json",
            headers={"User-Agent": USER_AGENT},
            timeout=10.0,
        )
        metadata = cast(dict[str, Any], response.json())
        yanked = set(cast(dict[str, Any], metadata.get("yanked_versions", {})))
        versions: list[tuple[Version, str]] = []
        for raw_version in cast(list[str], metadata.get("versions", [])):
            if raw_version in yanked:
                continue
            try:
                parsed = _bcr_version(raw_version)
            except InvalidVersion:
                sys.stderr.write(f"[DEBUG] Skipping unparseable BCR version {module_name} {raw_version}\n")
                continue
            if parsed.is_prerelease:
                continue
            versions.append((parsed, raw_version))
        if not versions:
            return None
        return max(versions, key=lambda item: item[0])[1]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[WARN] Failed fetching BCR metadata for {module_name}: {exc}\n")
        return None


def read_module_graph_versions(graph_path: Path) -> list[tuple[str, str]]:
    """Read every resolved direct/transitive module from Bazel mod graph JSON."""
    try:
        raw_graph: object = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"Cannot read Bazel module graph {graph_path}: {exc}") from exc
    if not isinstance(raw_graph, dict):
        raise ManifestError(f"Bazel module graph {graph_path} must contain a JSON object")
    graph = cast(dict[str, object], raw_graph)

    resolved: set[tuple[str, str]] = set()
    visited: set[str] = set()

    def visit(node: object) -> None:
        if not isinstance(node, dict):
            raise ManifestError(f"Invalid node in Bazel module graph {graph_path}")
        node_data = cast(dict[str, object], node)
        key = node_data.get("key", "")
        if not isinstance(key, str):
            raise ManifestError(f"Invalid module key in Bazel module graph {graph_path}")
        if key and key in visited:
            return
        if key:
            visited.add(key)

        name = node_data.get("name")
        version = node_data.get("version")
        if not isinstance(name, str) or not name:
            name = ""
        if not isinstance(version, str):
            version = ""
        if key and key != "<root>" and (not name or not version):
            parsed_name, separator, parsed_version = key.partition("@")
            name = name or parsed_name
            version = version or (parsed_version if separator else "")

        # "_" identifies modules supplied by a non-registry override. Their
        # source revisions are audited separately rather than against BCR.
        if key != "<root>" and name and version and version != "_":
            resolved.add((name, version))

        dependencies = node_data.get("dependencies", [])
        if not isinstance(dependencies, list):
            raise ManifestError(f"Invalid dependencies list in Bazel module graph {graph_path}")
        for dependency in cast(list[object], dependencies):
            visit(dependency)

    visit(graph)
    if not visited:
        raise ManifestError(f"Bazel module graph {graph_path} contains no module nodes")
    return sorted(resolved)


def check_bzlmod_versions(
    root: Path = ROOT,
    *,
    fetch_latest: Callable[[str], str | None] | None = None,
    graph_path: Path | None = None,
) -> list[tuple[str, str, str]]:
    """Check direct and resolved transitive Bzlmod modules against stable, non-yanked BCR versions."""
    latest_fetcher = fetch_latest or fetch_bcr_latest_version
    module_files = [root / "MODULE.bazel"]
    third_party = root / "third_party"
    if third_party.is_dir():
        module_files.extend(third_party.rglob("MODULE.bazel"))

    pins: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    pattern = re.compile(
        r'bazel_dep\s*\(\s*name\s*=\s*"([^"]+)"\s*,\s*version\s*=\s*"([^"]+)"',
        re.DOTALL,
    )
    for module_file in sorted(set(module_files)):
        if not module_file.is_file():
            continue
        relative = module_file.relative_to(root).as_posix()
        content = module_file.read_text(encoding="utf-8")
        for module_name, pinned in pattern.findall(content):
            key = (module_name, pinned)
            if key not in seen:
                seen.add(key)
                pins.append((module_name, pinned, relative))

    # Bazel 9.x no longer stores moduleDepGraph in MODULE.bazel.lock.
    # The supported complete graph interface is bazel mod graph --output=json.
    if graph_path is not None:
        for module_name, pinned in read_module_graph_versions(graph_path):
            key = (module_name, pinned)
            if key not in seen:
                seen.add(key)
                pins.append((module_name, pinned, "bazel mod graph (resolved graph)"))

    outdated: list[tuple[str, str, str]] = []
    for module_name, pinned, source in pins:
        if module_name in BCR_IGNORED_MODULES:
            continue
        compatibility_pin = BCR_COMPATIBILITY_PINS.get(module_name)
        if compatibility_pin:
            required, rationale = compatibility_pin
            if pinned != required:
                outdated.append((f"{module_name} ({source}; {rationale})", pinned, required))
            continue
        latest = latest_fetcher(module_name)
        if latest is None:
            outdated.append((f"{module_name} ({source}; BCR lookup failed)", pinned, "unverified"))
        elif _is_version_newer(pinned, latest):
            outdated.append((f"{module_name} ({source})", pinned, latest))
    return outdated


def check_latest_versions(
    deps: Sequence[DepEntry],
    cpp_deps: Sequence[_CppDepEntry] = (),
    dev_deps: Sequence[DevDepEntry] = (),
) -> list[tuple[str, str, str]]:
    """Return list of (package, pinned, latest) for outdated packages, respecting Pigweed authority."""
    outdated: list[tuple[str, str, str]] = []
    pw_entry = next((d for d in deps if d.get("name") == "pigweed"), None)
    _, pw_version = _parse_pip_spec(pw_entry.get("pip", "") if pw_entry else "")
    pw_constraints = get_pigweed_constraints(pigweed_version=pw_version)

    for entry in (*deps, *dev_deps):
        if not entry.get("check_latest", True) or not entry.get("pip"):
            continue
        name, pinned = _parse_pip_spec(entry["pip"])
        if not pinned:
            continue

        pw_req = pw_constraints.get(name.lower())
        if pw_req:
            try:
                parsed_pinned = Version(pinned)
                if not pw_req.specifier.contains(parsed_pinned):
                    outdated.append(
                        (
                            f"{name} (violates authoritative Pigweed requirement {pw_req.specifier})",
                            pinned,
                            str(pw_req.specifier),
                        )
                    )
                    continue
            except (InvalidVersion, TypeError) as exc:
                sys.stderr.write(
                    f"[DEBUG] Skipping Pigweed specifier check for unparseable version '{pinned}': {exc}\n"
                )

        try:
            is_pre = Version(pinned).is_prerelease
        except (InvalidVersion, TypeError) as exc:
            sys.stderr.write(f"[DEBUG] Falling back to tag heuristic for unparseable version '{pinned}': {exc}\n")
            is_pre = any(tag in pinned for tag in ("rc", "a", "b", "dev"))
        latest_str = fetch_latest_version(
            name, include_prerelease=is_pre, specifier=pw_req.specifier if pw_req else None
        )
        if latest_str and _is_version_newer(pinned, latest_str):
            outdated.append((name, pinned, latest_str))

    for cpp_dep in cpp_deps:
        if cpp_dep["ref_type"] == "heads" or not cpp_dep["check_latest"]:
            continue
        pinned = cpp_dep["version"]
        gh_latest = _fetch_github_latest_version(cpp_dep["github"])
        if gh_latest and _is_version_newer(
            pinned.lstrip("v").removeprefix("nanopb-"), gh_latest.lstrip("v").removeprefix("nanopb-")
        ):
            outdated.append((cpp_dep["name"], pinned, gh_latest))
    return outdated


def _fetch_github_latest_commit(repo: str, branch: str = "main") -> str | None:
    """Query GitHub API for the latest commit SHA on a branch."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github.v3+json"}
    try:
        resp = fetch_url_with_retry(
            f"https://api.github.com/repos/{repo}/commits/{branch}", headers=headers, timeout=8.0
        )
        sha: Any = cast(dict[str, Any], resp.json()).get("sha")
        return str(sha) if sha else None
    except (httpx.HTTPError, ValueError, KeyError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[WARN] GitHub commit query failed for {repo}@{branch}: {exc}\n")
        return None


def _is_github_commit_descendant(repo: str, ancestor_sha: str, commit_sha: str) -> bool | None:
    """Return whether commit_sha contains ancestor_sha, or None if GitHub cannot verify it."""
    if ancestor_sha == commit_sha:
        return True
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github.v3+json"}
    try:
        resp = fetch_url_with_retry(
            f"https://api.github.com/repos/{repo}/compare/{ancestor_sha}...{commit_sha}",
            headers=headers,
            timeout=8.0,
        )
        resp.raise_for_status()
        comparison = cast(dict[str, Any], resp.json())
        status = comparison.get("status")
        if status in {"ahead", "identical"}:
            return True
        if status in {"behind", "diverged"}:
            return False
        return None
    except (httpx.HTTPError, ValueError, KeyError, tenacity.RetryError) as exc:
        sys.stderr.write(
            f"[WARN] GitHub commit ancestry check failed for {repo} "
            f"({ancestor_sha[:8]}...{commit_sha[:8]}): {exc}\n"
        )
        return None


def _extract_regex_group(path: Path, pattern: str) -> str | None:
    if not path.is_file():
        return None
    match = re.search(pattern, path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return match.group(1) if match else None


def check_external_versions(
    root: Path = ROOT,
    *,
    fetch_version: Callable[[str], str | None] | None = None,
    fetch_commit: Callable[[str], str | None] | None = None,
    is_commit_descendant: Callable[[str, str, str], bool | None] | None = None,
    fetch_native_commit: Callable[[str, str], str | None] | None = None,
) -> list[tuple[str, str, str]]:
    """Audit external/native-mechanism pins (Renode, Arduino scripts, Bazel, GitHub submodules)."""
    version_fetcher = fetch_version or _fetch_github_latest_version
    commit_fetcher = fetch_commit or _fetch_github_latest_commit
    ancestry_checker = is_commit_descendant or _is_github_commit_descendant
    native_commit_fetcher = fetch_native_commit or _fetch_github_latest_commit
    outdated: list[tuple[str, str, str]] = []

    manifest_path = root / "requirements" / "runtime.toml"
    if manifest_path.is_file():
        data = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        toolchain_raw = data.get("toolchain")
        if isinstance(toolchain_raw, dict):
            toolchain = cast(dict[str, Any], toolchain_raw)
            renode_raw = toolchain.get("renode")
            if isinstance(renode_raw, dict):
                renode_spec = cast(dict[str, Any], renode_raw)
                pinned_val = renode_spec.get("version")
                if isinstance(pinned_val, str):
                    base_renode = pinned_val.split("+", 1)[0]
                    latest_renode = version_fetcher("renode/renode")
                    if latest_renode and _is_version_newer(base_renode, latest_renode.lstrip("v")):
                        outdated.append(("toolchain.renode (runtime.toml)", pinned_val, latest_renode))

    script_checks: tuple[tuple[str, Path, str, str], ...] = (
        (
            "arduino-cli (install_arduino_cli.sh)",
            root / "tools" / "ci" / "install_arduino_cli.sh",
            r'^VERSION="([^"]+)"',
            "arduino/arduino-cli",
        ),
        (
            "esp32:esp32 (install_espressif_core.sh)",
            root / "tools" / "ci" / "install_espressif_core.sh",
            r'^ESP32_CORE_VERSION="\$\{ESP32_CORE_VERSION:-([^}]+)\}"',
            "espressif/arduino-esp32",
        ),
        (
            "rules_cc (MODULE.bazel)",
            root / "MODULE.bazel",
            r'bazel_dep\(name = "rules_cc", version = "([^"]+)"\)',
            "bazelbuild/rules_cc",
        ),
    )
    for label, path, pattern, gh_repo in script_checks:
        pinned = _extract_regex_group(path, pattern)
        if not pinned:
            continue
        latest = version_fetcher(gh_repo)
        if latest and _is_version_newer(pinned.lstrip("v"), latest.lstrip("v")):
            outdated.append((label, pinned, latest))

    gitmodules_path = root / ".gitmodules"
    if gitmodules_path.is_file():
        gm_text = gitmodules_path.read_text(encoding="utf-8")
        for sub_match in re.finditer(
            r'\[submodule "([^"]+)"\]\s+path = ([^\n]+)\s+url = https://github\.com/([^/]+/[^/\s]+?)(?:\.git)?\s',
            gm_text,
        ):
            sub_path = sub_match.group(2).strip()
            gh_repo = sub_match.group(3).strip()
            head_file = root / ".git" / "modules" / sub_path / "HEAD"
            if not head_file.is_file():
                continue
            pinned_sha = head_file.read_text(encoding="utf-8").strip()
            if len(pinned_sha) != 40:
                continue
            latest_sha = commit_fetcher(gh_repo)
            if latest_sha and latest_sha != pinned_sha:
                contains_latest = ancestry_checker(gh_repo, latest_sha, pinned_sha)
                if contains_latest is False:
                    outdated.append((f"{sub_path} (.gitmodules)", pinned_sha[:8], latest_sha[:8]))
                elif contains_latest is None:
                    sys.stderr.write(
                        f"[WARN] Could not verify whether {sub_path} pin {pinned_sha[:8]} "
                        f"contains latest {gh_repo}@main {latest_sha[:8]}; skipping ancestry check\\n"
                    )

    # These two source pins are Git repositories rather than Bzlmod releases.
    # Check upstream master so future native-library updates are reported.
    native_pins = {
        "arduino_core_api": "arduino/ArduinoCore-API",
        "avr_libstdcpp_source": "modm-io/avr-libstdcpp",
    }
    module_files = [root / "MODULE.bazel"]
    third_party = root / "third_party"
    if third_party.is_dir():
        module_files.extend(third_party.rglob("MODULE.bazel"))
    for module_file in sorted(set(module_files)):
        if not module_file.is_file():
            continue
        module_text = module_file.read_text(encoding="utf-8")
        for block_match in re.finditer(r"git_repository\s*\((.*?)\n\)", module_text, re.DOTALL):
            block = block_match.group(1)
            name_match = re.search(r'name\s*=\s*"([^"]+)"', block)
            if not name_match or name_match.group(1) not in native_pins:
                continue
            name = name_match.group(1)
            commit_match = re.search(r'commit\s*=\s*"([0-9a-f]{40})"', block)
            if not commit_match:
                continue
            pinned_sha = commit_match.group(1)
            gh_repo = native_pins[name]
            latest_sha = native_commit_fetcher(gh_repo, "master")
            if latest_sha and latest_sha != pinned_sha:
                contains_latest = ancestry_checker(gh_repo, latest_sha, pinned_sha)
                if contains_latest is False:
                    outdated.append(
                        (f"{name} ({module_file.relative_to(root).as_posix()})", pinned_sha[:8], latest_sha[:8])
                    )
                elif contains_latest is None:
                    sys.stderr.write(
                        f"[WARN] Could not verify whether {name} pin {pinned_sha[:8]} contains "
                        f"latest {gh_repo}@master {latest_sha[:8]}\n"
                    )

    return outdated


def _to_apk_version(version: str) -> str:
    """Convert Python pre-release notation to APK (Alpine) version notation."""
    try:
        if not Version(version).is_prerelease:
            return version
    except (InvalidVersion, TypeError) as exc:
        sys.stderr.write(f"[DEBUG] Failed to parse version string '{version}': {exc}\n")
    converted = re.sub(r"(\d)a(\d+)$", r"\1_alpha\2", version)
    converted = re.sub(r"(\d)b(\d+)$", r"\1_beta\2", version)
    converted = re.sub(r"(\d)rc(\d+)$", r"\1_rc\2", version)
    return re.sub(r"\.dev(\d+)$", r"_pre\1", converted)


def update_feeds(
    deps: Sequence[DepEntry],
    *,
    dev_deps: Sequence[DevDepEntry] = (),
    dry_run: bool = False,
    verify_hashes: bool = False,
) -> bool:
    if not FEEDS_DIR.exists():
        return False

    feed_entries = [(dep.get("openwrt", ""), dep.get("pip", ""), dep["name"]) for dep in deps]
    feed_entries.extend(
        (dep.get("openwrt", ""), dep.get("pip", ""), dep["name"]) for dep in dev_deps if dep.get("openwrt")
    )

    any_updated = False
    for openwrt_pkg, pip_spec, dependency_name in feed_entries:
        pip_name, version = _parse_pip_spec(pip_spec)
        makefile = FEEDS_DIR / openwrt_pkg / "Makefile"
        if not openwrt_pkg.startswith("python3-") or not version or not makefile.exists():
            continue

        content = makefile.read_text(encoding="utf-8")
        pkg_version = _to_apk_version(version)
        new_content = re.sub(r"PKG_VERSION:=[^\n]+", f"PKG_VERSION:={pkg_version}", content)
        if re.search(r"^\s*include\b.*\bpypi\.mk\b", content, re.MULTILINE):
            for obsolete in (
                "PYTHON3_PKG_WHEEL_VERSION",
                "PKG_SOURCE",
                "PKG_BUILD_DIR",
                "PYPI_SOURCE_NAME",
                "PYPI_SOURCE_NAME_VERSION",
            ):
                new_content = re.sub(rf"{obsolete}:=[^\n]+\n?", "", new_content)
        else:
            pkg_src = f"PKG_SOURCE:={pip_name}-{version}.tar.gz"
            new_content = re.sub(r"PKG_SOURCE:=[^\n]+\.tar\.gz", pkg_src, new_content)
            new_content = re.sub(
                r"PKG_BUILD_DIR:=[^\n]+", f"PKG_BUILD_DIR:=$(BUILD_DIR)/pypi/{pip_name}-{version}", new_content
            )

        version_changed = new_content != content
        if "PKG_HASH:=" in content and (
            verify_hashes or version_changed or bool(re.search(r"PKG_HASH:=\s*$", content, re.MULTILINE))
        ):
            new_hash = fetch_pypi_sdist_hash(pip_name, version)
            if new_hash:
                new_content = re.sub(r"PKG_HASH:=[^\n]+", f"PKG_HASH:={new_hash}", new_content)

        if _write_if_changed(makefile, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {makefile} ({dependency_name}) to version {version}\n")
    return any_updated



def update_toolchain_files(*, dry_run: bool = False) -> bool:
    """Synchronize CI toolchain pins from requirements/runtime.toml."""
    data = tomllib.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    toolchain = data.get("toolchain", {})
    if not isinstance(toolchain, dict):
        raise ManifestError("Manifest [toolchain] must be a table")

    def get_value(section: str, key: str) -> str:
        entry = toolchain.get(section, {})
        value = entry.get(key) if isinstance(entry, dict) else None
        if not isinstance(value, str) or not value:
            raise ManifestError(f"Missing [toolchain.{section}].{key}")
        return value

    esp32_default = (
        'ESP32_CORE_VERSION="deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_toolchain_files(dry_run=no_write), ROOT / "requirements" / "runtime.toml"),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
 + "{ESP32_CORE_VERSION:-"
        + get_value("esp32_core", "version") + '}"'
    )
    targets: list[tuple[Path, tuple[tuple[str, str], ...]]] = [
        (ROOT / ".bazelversion", ()),
        (
            ROOT / ".github" / "actions" / "setup-buf" / "action.yml",
            ((r'(?m)^    default: "[^"]+"deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
, f'    default: "{get_value("buf", "version")}"'),),
        ),
        (
            ROOT / "tools" / "ci" / "install_arduino_cli.sh",
            (
                (r'(?m)^readonly VERSION="[^"]+"deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
, f'readonly VERSION="{get_value("arduino_cli", "version")}"'),
                (r'(?m)^readonly SHA256="[^"]+"deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
, f'readonly SHA256="{get_value("arduino_cli", "sha256")}"'),
            ),
        ),
        (
            ROOT / "tools" / "ci" / "install_espressif_core.sh",
            ((r'(?m)^ESP32_CORE_VERSION="\\$\\{ESP32_CORE_VERSION:-[^}]+\\}"deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
, esp32_default),),
        ),
        (
            ROOT / "tools" / "ci" / "install_bloaty.sh",
            (
                (r'(?m)^readonly BLOATY_TAG="[^"]+"deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
, f'readonly BLOATY_TAG="{get_value("bloaty", "tag")}"'),
                (r'(?m)^readonly SHA256="[^"]+"deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
, f'readonly SHA256="{get_value("bloaty", "sha256")}"'),
            ),
        ),
    ]

    changed = False
    for path, replacements in targets:
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8")
        updated = get_value("bazel", "version") + "\\n" if path == ROOT / ".bazelversion" else content
        for pattern, replacement in replacements:
            updated, count = re.subn(pattern, replacement, updated, count=1)
            if count != 1:
                raise ManifestError(f"Could not synchronize toolchain pin in {path}: {pattern}")
        changed = _write_if_changed(path, updated, dry_run=dry_run) or changed
    return changed


def update_workflows(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir = ROOT / ".github" / "workflows"
    actions_dir = ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False

    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, protobuf_pip_version = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not protobuf_pip_version:
        return False
    parts = protobuf_pip_version.split(".")
    is_modern_pb = len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"}
    protoc_version = f"{parts[1]}.{parts[2]}" if is_modern_pb else protobuf_pip_version

    target_files = sorted(workflows_dir.glob("*.yml"))
    if actions_dir.exists():
        target_files.extend(sorted(actions_dir.glob("**/*.yml")))

    any_updated = False
    for wf in target_files:
        content = wf.read_text(encoding="utf-8")
        new_content = re.sub(r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_version}", content)
        new_content = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={protobuf_pip_version}", new_content)
        if "setup-protoc" in str(wf):
            new_content = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_version}\g<2>", new_content)
        if _write_if_changed(wf, new_content, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_version}, protobuf={protobuf_pip_version})\n")
    return any_updated


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None,
        typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json"),
    ] = None,
) -> None:
    manifest = load_manifest()
    deps, cpp_deps, dev_deps = manifest.runtime, manifest.cpp, manifest.dev

    if print_openwrt:
        sys.stdout.write("\n".join(collect_openwrt_packages(deps)) + "\n")
        raise SystemExit(0)
    if print_pip:
        sys.stdout.write("\n".join(collect_pip_specs(deps)) + "\n")
        raise SystemExit(0)

    no_write = check or dry_run
    version_str = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.is_file() else ECOSYSTEM_VERSION
    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = [
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(deps, dev_deps=dev_deps, dry_run=no_write, verify_hashes=check_latest or not no_write),
            FEEDS_DIR,
        ),
        (update_cpp_install_script(cpp_deps, dry_run=no_write), ARDUINO_INSTALL_SCRIPT_PATH),
        (update_tox_dev_deps(dev_deps, deps, dry_run=no_write), TOX_PATH),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    ]
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if dry_run:
        if changed_paths:
            print("[dry-run] The following files/manifests would be modified:")
            for path in changed_paths:
                print(f"  {path}")
        else:
            print("[dry-run] All dependency manifests are up to date.")

    if check_latest:
        outdated = check_latest_versions(deps, cpp_deps, dev_deps)
        if outdated:
            print("Outdated dependencies:")
            for name, pinned, latest in outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All dependencies are up to date.")
        bzlmod_outdated = check_bzlmod_versions(graph_path=bzlmod_graph)
        if bzlmod_outdated:
            print("Outdated Bzlmod dependencies:")
            for name, pinned, latest in bzlmod_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            fail = True
        else:
            print("All Bazel Central Registry dependencies are up to date.")
        external_outdated = check_external_versions()
        if external_outdated:
            print("External/native-mechanism updates available:")
            for name, pinned, latest in external_outdated:
                print(f"  {name}: {pinned} -> {latest}")
            if strict_external:
                fail = True

    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
