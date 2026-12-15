#!/usr/bin/env python3
"""Generate derived dependency files from the runtime manifest."""

from __future__ import annotations

import importlib.metadata
import json
import os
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

ROOT = (
    Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
    else Path(__file__).resolve().parents[2]
)
VERSION_PATH = ROOT / "VERSION"
ECOSYSTEM_VERSION = VERSION_PATH.read_text(encoding="utf-8").strip() if VERSION_PATH.exists() else "2.8.8"
USER_AGENT = f"McuBridge-DepsSync/{ECOSYSTEM_VERSION}"
MANIFEST_PATH = ROOT / "requirements" / "runtime.toml"
REQUIREMENTS_PATH = ROOT / "requirements" / "runtime.txt"
DEV_REQUIREMENTS_PATH = ROOT / "requirements" / "dev.txt"
BOOTSTRAP_REQUIREMENTS_PATH = ROOT / "requirements" / "bootstrap.txt"
SDK_BUILD_REQUIREMENTS_PATH = ROOT / "requirements" / "sdk-build.txt"
OPENWRT_REQUIREMENTS_PATH = ROOT / "requirements" / "openwrt.txt"
PYPROJECT_PATH = ROOT / "pyproject.toml"
MAKEFILE_PATH = ROOT / "mcubridge" / "Makefile"
FEEDS_DIR = ROOT / "feeds"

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
    "rules_java": (
        "9.9.0",
        "rules_java 10.0.0 drops compatibility_level=1 and breaks bazel mod deps with protobuf 36.2",
    ),
    "abseil-cpp": (
        "20260107.1",
        "abseil-cpp 20260817.0 adds a non-dev gloop dependency pulling grpc/boringssl/tcmalloc/googleapis",
    ),
}

_OBSOLETE_PYPI_MK_VARS = (
    "PYTHON3_PKG_WHEEL_VERSION",
    "PKG_SOURCE",
    "PKG_BUILD_DIR",
    "PYPI_SOURCE_NAME",
    "PYPI_SOURCE_NAME_VERSION",
)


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


def _ensure_root_on_path() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def _gh_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT, "Accept": "application/vnd.github.v3+json"}


def _iter_module_files(root: Path) -> list[Path]:
    files = [root / "MODULE.bazel"]
    third_party = root / "third_party"
    if third_party.is_dir():
        files.extend(third_party.rglob("MODULE.bazel"))
    return [f for f in sorted(set(files)) if f.is_file()]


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
            name=e.get("name") or e.get("openwrt", "").strip() or "(unnamed)",
            openwrt=e.get("openwrt", "").strip(),
            pip=e.get("pip", "").strip(),
            bazel=bool(e.get("bazel", True)),
            check_latest=bool(e.get("check_latest", True)),
            gateway=bool(e.get("gateway", False)),
            edge=bool(e.get("edge", True)),
        )
        for e in entries
    ]

    normalized_cpp: list[_CppDepEntry] = []
    for e in data.get("cpp_dependency", []):
        raw_files = e.get("files", [])
        if not isinstance(raw_files, list) or not all(
            isinstance(f, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", f) for f in cast(list[object], raw_files)
        ):
            raise ManifestError(f"Invalid files list for C++ dependency: {e.get('name', '(unnamed)')}")
        sha256 = e.get("sha256", "").strip().lower()
        name = e.get("name", "").strip()
        if sha256 and not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ManifestError(f"Invalid SHA-256 digest for C++ dependency: {name}")
        normalized_cpp.append(
            _CppDepEntry(
                name=name,
                github=e.get("github", "").strip(),
                ref_type=e.get("ref_type", "tags").strip(),
                version=e.get("version", "").strip(),
                check_latest=bool(e.get("check_latest", True)),
                check_file=e.get("check_file", "").strip(),
                sha256=sha256,
                rationale=e.get("rationale", "").strip(),
                target_dir=e.get("target_dir", "").strip(),
                files=cast(list[str], raw_files),
            )
        )

    normalized_dev = [
        DevDepEntry(
            name=e.get("name", "").strip(),
            pip=e.get("pip", "").strip(),
            bazel=bool(e.get("bazel", True)),
            rationale=e.get("rationale", "").strip(),
            check_latest=bool(e.get("check_latest", True)),
            openwrt=e.get("openwrt", "").strip(),
            bootstrap=bool(e.get("bootstrap", False)),
            sdk_build=bool(e.get("sdk_build", False)),
        )
        for e in data.get("dev_dependency", [])
    ]
    cpp_names = [e["name"] for e in normalized_cpp]
    dups = sorted(n for n in set(cpp_names) if cpp_names.count(n) > 1)
    if dups:
        raise ManifestError("Duplicate C++ dependency names: " + ", ".join(dups))
    return ManifestData(runtime=normalized_runtime, cpp=normalized_cpp, dev=normalized_dev)


def _requirement_exclusions() -> tuple[set[str], set[str]]:
    _ensure_root_on_path()
    from tools.audit.render_requirements import BUILD_ONLY, SYSTEM_ONLY

    return BUILD_ONLY, SYSTEM_ONLY


def _render_requirement_manifest(
    key: str,
    deps: Sequence[DepEntry] = (),
    dev_deps: Sequence[DevDepEntry] = (),
) -> str:
    _ensure_root_on_path()
    from tools.audit.render_requirements import render as render_requirement_manifests

    return render_requirement_manifests({"dependency": list(deps), "dev_dependency": list(dev_deps)})[key]


def collect_pip_specs(deps: Sequence[DepEntry], *, gateway: bool = False) -> list[str]:
    build_only, system_only = _requirement_exclusions()
    specs = {
        d["pip"] for d in deps if d.get("pip") and d["name"] not in build_only and (gateway or d.get("edge", True))
    }
    return sorted(s for s in specs if not any(s.startswith(p) for p in system_only))


def collect_bazel_pip_specs(deps: Sequence[DepEntry], dev_deps: Sequence[DevDepEntry]) -> list[str]:
    """Return manifest-declared pip dependencies selected for Bazel."""
    return sorted({d["pip"] for d in (*deps, *dev_deps) if d.get("pip") and d.get("bazel", True)})


def collect_openwrt_packages(deps: Sequence[DepEntry], *, edge_only: bool = False) -> list[str]:
    build_only, _ = _requirement_exclusions()
    return [
        d["openwrt"]
        for d in deps
        if d.get("openwrt") and d["name"] not in build_only and (not edge_only or d.get("edge", True))
    ]


def _write_if_changed(path: Path, content: str, *, dry_run: bool = False) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    if not dry_run:
        path.write_text(content, encoding="utf-8")
    return True


def sync_metadata(version: str = ECOSYSTEM_VERSION, repo_root: Path = ROOT, *, dry_run: bool = False) -> list[Path]:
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
        updated, matches = re.subn(
            pattern, replacement.format(version=version), target.read_text(encoding="utf-8"), count=count
        )
        if matches == 0:
            raise RuntimeError(f"Could not find version metadata to update in {target}")
        if _write_if_changed(target, updated, dry_run=dry_run):
            changed.append(target)
    return changed


def write_requirements(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    return _write_if_changed(REQUIREMENTS_PATH, _render_requirement_manifest("runtime", deps), dry_run=dry_run)


def update_pyproject(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    if not PYPROJECT_PATH.exists():
        return False
    body = "\n".join(f'    "{spec}",' for spec in collect_pip_specs(deps))
    updated = re.sub(
        r"(?ms)^dependencies = \[\n.*?\n\]",
        f"dependencies = [\n{body}\n]",
        PYPROJECT_PATH.read_text(encoding="utf-8"),
        count=1,
    )
    return _write_if_changed(PYPROJECT_PATH, updated, dry_run=dry_run)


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
    text = path.read_text(encoding="utf-8")
    if BLOCK_START not in text or BLOCK_END not in text:
        raise ManifestError(f"{label} is missing dependency markers; cannot inject dependencies")
    tokens = collect_openwrt_packages(deps, edge_only=edge_only)
    block = "\n".join(["\tDEPENDS+= \\", *format_openwrt_lines(tokens)] if tokens else ["\tDEPENDS+="])
    return _write_if_changed(path, _replace_marked_block(text, BLOCK_START, BLOCK_END, block), dry_run=dry_run)


def update_makefile(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    return _update_makefile(MAKEFILE_PATH, deps, edge_only=True, dry_run=dry_run)


def write_dev_requirements(
    dev_deps: Sequence[DevDepEntry], runtime_deps: Sequence[DepEntry] = (), *, dry_run: bool = False
) -> bool:
    """Render all development and CI Python tools from runtime.toml."""
    return _write_if_changed(
        DEV_REQUIREMENTS_PATH, _render_requirement_manifest("dev", runtime_deps, dev_deps), dry_run=dry_run
    )


def write_bootstrap_requirements(dev_deps: Sequence[DevDepEntry], *, dry_run: bool = False) -> bool:
    """Render the minimal CI bootstrap tools selected in runtime.toml."""
    return _write_if_changed(
        BOOTSTRAP_REQUIREMENTS_PATH, _render_requirement_manifest("bootstrap", dev_deps=dev_deps), dry_run=dry_run
    )


def write_sdk_build_requirements(dev_deps: Sequence[DevDepEntry], *, dry_run: bool = False) -> bool:
    """Render pinned packages injected into the OpenWrt SDK host Python."""
    return _write_if_changed(
        SDK_BUILD_REQUIREMENTS_PATH, _render_requirement_manifest("sdk-build", dev_deps=dev_deps), dry_run=dry_run
    )


def write_openwrt_requirements(
    deps: Sequence[DepEntry], dev_deps: Sequence[DevDepEntry], *, dry_run: bool = False
) -> bool:
    """Render only Python packages represented by OpenWrt feed packages."""
    return _write_if_changed(
        OPENWRT_REQUIREMENTS_PATH, _render_requirement_manifest("openwrt", deps, dev_deps), dry_run=dry_run
    )


def _parse_pip_spec(spec: str) -> tuple[str, str]:
    """Extract (package_name, pinned_version) from a pip spec using packaging.Requirement."""
    if not spec:
        return "", ""
    try:
        req = Requirement(spec)
        return req.name, next((s.version for s in req.specifier if s.operator in ("==", "===")), "")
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

    for req_str in req_list or ():
        try:
            req = Requirement(req_str)
            if (not req.marker or req.marker.evaluate()) and req.specifier:
                constraints[req.name.lower()] = req
        except (InvalidRequirement, ValueError):
            continue
    return constraints


def _parse_candidate_version(version_str: str, include_prerelease: bool, specifier: Any | None) -> Version | None:
    try:
        v = Version(version_str)
    except (InvalidVersion, ValueError) as exc:
        sys.stderr.write(f"[DEBUG] Skipping unparseable version string '{version_str}': {exc}\n")
        return None
    if (include_prerelease or not v.is_prerelease) and (specifier is None or specifier.contains(v)):
        return v
    return None


def fetch_latest_version(
    package_name: str, *, include_prerelease: bool = False, specifier: Any | None = None
) -> str | None:
    """Query PyPI JSON API for the latest release version, optionally constrained by specifier."""
    try:
        raw_data: object = fetch_url_with_retry(
            f"https://pypi.org/pypi/{package_name}/json", headers={"User-Agent": USER_AGENT}
        ).json()
        if not isinstance(raw_data, dict):
            return None
        data = cast(dict[str, object], raw_data)
        raw_releases = data.get("releases", {})
        releases = cast(dict[str, list[dict[str, object]]], raw_releases) if isinstance(raw_releases, dict) else {}
        parsed = [
            v
            for v_str, files in releases.items()
            if files
            and any(not item.get("yanked", False) for item in files)
            and (v := _parse_candidate_version(v_str, include_prerelease, specifier)) is not None
        ]
        if parsed:
            return str(max(parsed))
        raw_info = data.get("info", {})
        info_version = cast(dict[str, object], raw_info).get("version") if isinstance(raw_info, dict) else None
        if (
            isinstance(info_version, str)
            and info_version
            and any(not item.get("yanked", False) for item in releases.get(info_version, []))
            and _parse_candidate_version(info_version, include_prerelease, specifier) is not None
        ):
            return info_version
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
        for item in resp.json().get("urls", []):
            if item.get("packagetype") == "sdist" and not item.get("yanked", False):
                return str(item.get("digests", {}).get("sha256") or "")
        return None
    except (httpx.HTTPError, ValueError, KeyError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[WARN] Failed fetching sdist hash for {package_name}=={version}: {exc}\n")
        return None


def _fetch_github_latest_version(repo: str) -> str | None:
    """Query GitHub API for latest release or tag using HTTPX."""
    headers = _gh_headers()
    try:
        resp = fetch_url_with_retry(
            f"https://api.github.com/repos/{repo}/releases/latest", headers=headers, timeout=8.0
        )
        tag: Any = cast(dict[str, Any], resp.json()).get("tag_name")
        if tag is not None:
            return str(tag)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, tenacity.RetryError) as exc:
        sys.stderr.write(f"[DEBUG] GitHub latest release failed for {repo} ({exc}), falling back to tags...\n")
        try:
            tags = cast(
                list[dict[str, Any]],
                fetch_url_with_retry(f"https://api.github.com/repos/{repo}/tags", headers=headers, timeout=8.0).json(),
            )
            if tags and "name" in tags[0]:
                return str(tags[0]["name"])
        except (httpx.HTTPError, ValueError, KeyError, IndexError, tenacity.RetryError) as tag_exc:
            sys.stderr.write(f"[WARN] GitHub tags query failed for {repo}: {tag_exc}\n")
    return None


def _is_version_newer(pinned: str, latest: str) -> bool:
    try:
        return Version(latest) > Version(pinned)
    except (InvalidVersion, TypeError):
        return latest != pinned


def _bcr_version(version: str) -> Version:
    """Parse BCR versions, normalizing YYYY-MM-DD dates and BCR build suffixes."""
    normalized = re.sub(r"^(\d{4})-(\d{2})-(\d{2})(?=$|[.+])", r"\1.\2.\3", version)
    return Version(normalized.replace(".bcr.", "+bcr."))


def fetch_bcr_latest_version(module_name: str) -> str | None:
    """Return the newest stable, non-yanked version registered in the Bazel Central Registry."""
    try:
        metadata = cast(
            dict[str, Any],
            fetch_url_with_retry(
                f"https://bcr.bazel.build/modules/{module_name}/metadata.json",
                headers={"User-Agent": USER_AGENT},
                timeout=10.0,
            ).json(),
        )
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
            if not parsed.is_prerelease:
                versions.append((parsed, raw_version))
        return max(versions, key=lambda item: item[0])[1] if versions else None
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

    resolved: set[tuple[str, str]] = set()
    visited: set[str] = set()

    def visit(node: object) -> None:
        if not isinstance(node, dict):
            raise ManifestError(f"Invalid node in Bazel module graph {graph_path}")
        nd = cast(dict[str, object], node)
        key = nd.get("key", "")
        if not isinstance(key, str):
            raise ManifestError(f"Invalid module key in Bazel module graph {graph_path}")
        if key and key in visited:
            return
        if key:
            visited.add(key)

        raw_name, raw_version = nd.get("name"), nd.get("version")
        name = raw_name if isinstance(raw_name, str) else ""
        version = raw_version if isinstance(raw_version, str) else ""
        if key and key != "<root>" and (not name or not version):
            parsed_name, sep, parsed_ver = key.partition("@")
            name = name or parsed_name
            version = version or (parsed_ver if sep else "")
        if key != "<root>" and name and version and version != "_":
            resolved.add((name, version))

        deps = nd.get("dependencies", [])
        if not isinstance(deps, list):
            raise ManifestError(f"Invalid dependencies list in Bazel module graph {graph_path}")
        for dep in cast(list[object], deps):
            visit(dep)

    visit(cast(dict[str, object], raw_graph))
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
    pins: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    pattern = re.compile(r'bazel_dep\s*\(\s*name\s*=\s*"([^"]+)"\s*,\s*version\s*=\s*"([^"]+)"', re.DOTALL)

    def _add_pin(module_name: str, pinned: str, source: str) -> None:
        if (module_name, pinned) not in seen:
            seen.add((module_name, pinned))
            pins.append((module_name, pinned, source))

    for module_file in _iter_module_files(root):
        rel = module_file.relative_to(root).as_posix()
        for mod, pinned in pattern.findall(module_file.read_text(encoding="utf-8")):
            _add_pin(mod, pinned, rel)
    if graph_path is not None:
        for mod, pinned in read_module_graph_versions(graph_path):
            _add_pin(mod, pinned, "bazel mod graph (resolved graph)")

    outdated: list[tuple[str, str, str]] = []
    for mod, pinned, source in pins:
        if mod in BCR_IGNORED_MODULES:
            continue
        if compat := BCR_COMPATIBILITY_PINS.get(mod):
            required, rationale = compat
            if pinned != required:
                outdated.append((f"{mod} ({source}; {rationale})", pinned, required))
            continue
        latest = latest_fetcher(mod)
        if latest is None:
            outdated.append((f"{mod} ({source}; BCR lookup failed)", pinned, "unverified"))
        elif _is_version_newer(pinned, latest):
            outdated.append((f"{mod} ({source})", pinned, latest))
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
                if not pw_req.specifier.contains(Version(pinned)):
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
    try:
        resp = fetch_url_with_retry(
            f"https://api.github.com/repos/{repo}/commits/{branch}", headers=_gh_headers(), timeout=8.0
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
    try:
        resp = fetch_url_with_retry(
            f"https://api.github.com/repos/{repo}/compare/{ancestor_sha}...{commit_sha}",
            headers=_gh_headers(),
            timeout=8.0,
        )
        resp.raise_for_status()
        status = cast(dict[str, Any], resp.json()).get("status")
        return True if status in {"ahead", "identical"} else False if status in {"behind", "diverged"} else None
    except (httpx.HTTPError, ValueError, KeyError, tenacity.RetryError) as exc:
        sys.stderr.write(
            f"[WARN] GitHub commit ancestry check failed for {repo} ({ancestor_sha[:8]}...{commit_sha[:8]}): {exc}\n"
        )
        return None


def _extract_regex_group(path: Path, pattern: str) -> str | None:
    if not path.is_file():
        return None
    match = re.search(pattern, path.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return match.group(1) if match else None


def _record_commit_pin(
    outdated: list[tuple[str, str, str]],
    label: str,
    gh_repo: str,
    branch: str,
    pinned_sha: str,
    latest_sha: str | None,
    ancestry_checker: Callable[[str, str, str], bool | None],
) -> None:
    if not latest_sha or latest_sha == pinned_sha:
        return
    contains_latest = ancestry_checker(gh_repo, latest_sha, pinned_sha)
    if contains_latest is False:
        outdated.append((label, pinned_sha[:8], latest_sha[:8]))
    elif contains_latest is None:
        sys.stderr.write(
            f"[WARN] Could not verify whether {label} pin {pinned_sha[:8]} "
            f"contains latest {gh_repo}@{branch} {latest_sha[:8]}\n"
        )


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

    script_checks = (
        (
            "Renode (MODULE.bazel)",
            root / "MODULE.bazel",
            r"renode-([0-9][0-9.]+)\.linux-portable\.tar\.gz",
            "renode/renode",
        ),
        ("Bazel CLI (.bazelversion)", root / ".bazelversion", r"^([0-9][0-9.]+)$", "bazelbuild/bazel"),
        (
            "Bazelisk (workflow setup)",
            root / ".github/workflows/ci.yml",
            r"(?m)^          bazelisk-version: ([0-9.]+)$",
            "bazelbuild/bazelisk",
        ),
        (
            "Buf CLI (setup-buf)",
            root / ".github/actions/setup-buf/action.yml",
            r'(?m)^    default: "([^"]+)"$',
            "bufbuild/buf",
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
        if (
            pinned
            and (latest := version_fetcher(gh_repo))
            and _is_version_newer(pinned.lstrip("v"), latest.lstrip("v"))
        ):
            outdated.append((label, pinned, latest))

    gitmodules_path = root / ".gitmodules"
    if gitmodules_path.is_file():
        for m in re.finditer(
            r'\[submodule "([^"]+)"\]\s+path = ([^\n]+)\s+url = https://github\.com/([^/]+/[^/\s]+?)(?:\.git)?\s',
            gitmodules_path.read_text(encoding="utf-8"),
        ):
            sub_path, gh_repo = m.group(2).strip(), m.group(3).strip()
            head_file = root / ".git" / "modules" / sub_path / "HEAD"
            if head_file.is_file() and len(pinned_sha := head_file.read_text(encoding="utf-8").strip()) == 40:
                _record_commit_pin(
                    outdated,
                    f"{sub_path} (.gitmodules)",
                    gh_repo,
                    "main",
                    pinned_sha,
                    commit_fetcher(gh_repo),
                    ancestry_checker,
                )

    native_pins = {"arduino_core_api": "arduino/ArduinoCore-API", "avr_libstdcpp_source": "modm-io/avr-libstdcpp"}
    for module_file in _iter_module_files(root):
        for block_match in re.finditer(
            r"git_repository\s*\((.*?)\n\)", module_file.read_text(encoding="utf-8"), re.DOTALL
        ):
            block = block_match.group(1)
            name_m = re.search(r'name\s*=\s*"([^"]+)"', block)
            commit_m = re.search(r'commit\s*=\s*"([0-9a-f]{40})"', block)
            if name_m and commit_m and (gh_repo := native_pins.get(name_m.group(1))):
                _record_commit_pin(
                    outdated,
                    f"{name_m.group(1)} ({module_file.relative_to(root).as_posix()})",
                    gh_repo,
                    "master",
                    commit_m.group(1),
                    native_commit_fetcher(gh_repo, "master"),
                    ancestry_checker,
                )
    return outdated


def _to_apk_version(version: str) -> str:
    """Convert Python pre-release notation to APK (Alpine) version notation."""
    try:
        if not Version(version).is_prerelease:
            return version
    except (InvalidVersion, TypeError) as exc:
        sys.stderr.write(f"[DEBUG] Failed to parse version string '{version}': {exc}\n")
    for pattern, repl in (
        (r"(\d)a(\d+)$", r"\1_alpha\2"),
        (r"(\d)b(\d+)$", r"\1_beta\2"),
        (r"(\d)rc(\d+)$", r"\1_rc\2"),
        (r"\.dev(\d+)$", r"_pre\1"),
    ):
        version = re.sub(pattern, repl, version)
    return version


def update_feeds(
    deps: Sequence[DepEntry],
    *,
    dev_deps: Sequence[DevDepEntry] = (),
    dry_run: bool = False,
    verify_hashes: bool = False,
) -> bool:
    if not FEEDS_DIR.exists():
        return False
    entries = [(d.get("openwrt", ""), d.get("pip", ""), d["name"]) for d in deps] + [
        (d.get("openwrt", ""), d.get("pip", ""), d["name"]) for d in dev_deps if d.get("openwrt")
    ]
    any_updated = False
    for openwrt_pkg, pip_spec, dep_name in entries:
        pip_name, version = _parse_pip_spec(pip_spec)
        makefile = FEEDS_DIR / openwrt_pkg / "Makefile"
        if not openwrt_pkg.startswith("python3-") or not version or not makefile.exists():
            continue
        content = makefile.read_text(encoding="utf-8")
        updated = re.sub(r"PKG_VERSION:=[^\n]+", f"PKG_VERSION:={_to_apk_version(version)}", content)
        if re.search(r"^\s*include\b.*\bpypi\.mk\b", content, re.MULTILINE):
            for obsolete in _OBSOLETE_PYPI_MK_VARS:
                updated = re.sub(rf"{obsolete}:=[^\n]+\n?", "", updated)
        else:
            updated = re.sub(r"PKG_SOURCE:=[^\n]+\.tar\.gz", f"PKG_SOURCE:={pip_name}-{version}.tar.gz", updated)
            updated = re.sub(
                r"PKG_BUILD_DIR:=[^\n]+", f"PKG_BUILD_DIR:=$(BUILD_DIR)/pypi/{pip_name}-{version}", updated
            )
        if "PKG_HASH:=" in content and verify_hashes and (new_hash := fetch_pypi_sdist_hash(pip_name, version)):
            updated = re.sub(r"PKG_HASH:=[^\n]+", f"PKG_HASH:={new_hash}", updated)
        if _write_if_changed(makefile, updated, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {makefile} ({dep_name}) to version {version}\n")
    return any_updated


def update_workflows(deps: Sequence[DepEntry], *, dry_run: bool = False) -> bool:
    workflows_dir, actions_dir = ROOT / ".github" / "workflows", ROOT / ".github" / "actions"
    if not workflows_dir.exists():
        return False
    pb_dep = next((d for d in deps if d.get("name") == "protobuf"), None)
    _, pb_ver = _parse_pip_spec(pb_dep.get("pip", "") if pb_dep else "")
    if not pb_ver:
        return False
    parts = pb_ver.split(".")
    protoc_ver = f"{parts[1]}.{parts[2]}" if len(parts) >= 3 and parts[0] in {"7", "6", "5", "4"} else pb_ver
    targets = sorted(workflows_dir.glob("*.yml")) + (
        sorted(actions_dir.glob("**/*.yml")) if actions_dir.exists() else []
    )
    any_updated = False
    for wf in targets:
        updated = re.sub(
            r"""PROTOC_VERSION=(?!["']?\$\{\{)[^\n]+""", f"PROTOC_VERSION={protoc_ver}", wf.read_text(encoding="utf-8")
        )
        updated = re.sub(r"protobuf==\d+\.\d+(\.\d+)?", f"protobuf=={pb_ver}", updated)
        if "setup-protoc" in str(wf):
            updated = re.sub(r"(default:\s*['\"])\d+\.\d+(['\"])", rf"\g<1>{protoc_ver}\g<2>", updated)
        if _write_if_changed(wf, updated, dry_run=dry_run):
            any_updated = True
            if not dry_run:
                sys.stderr.write(f"Updated {wf.name} (protoc={protoc_ver}, protobuf={pb_ver})\n")
    return any_updated


def _print_outdated(items: Sequence[tuple[str, str, str]], header: str, ok_msg: str | None = None) -> bool:
    if items:
        print(header)
        for name, pinned, latest in items:
            print(f"  {name}: {pinned} -> {latest}")
        return True
    if ok_msg:
        print(ok_msg)
    return False


cli = typer.Typer(help="Generate derived dependency files from the runtime manifest.", add_completion=False)


@cli.command()
def main(
    check: Annotated[bool, typer.Option("--check", help="Exit with status 1 if files would change")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show whether files would change without writing")] = False,
    check_latest: Annotated[bool, typer.Option("--check-latest", help="Check PyPI/GitHub for outdated pins")] = False,
    skip_network: Annotated[
        bool, typer.Option("--skip-network", help="Skip network hash verification while synchronizing local outputs")
    ] = False,
    strict_external: Annotated[
        bool, typer.Option("--strict-external", help="Fail when external/native-mechanism dependencies are outdated")
    ] = False,
    print_openwrt: Annotated[bool, typer.Option("--print-openwrt", help="Print OpenWrt package names")] = False,
    print_pip: Annotated[bool, typer.Option("--print-pip", help="Print pip requirement specifiers")] = False,
    bzlmod_graph: Annotated[
        Path | None, typer.Option("--bzlmod-graph", help="JSON output captured from bazel mod graph --output=json")
    ] = None,
) -> None:
    if bzlmod_graph is not None and not bzlmod_graph.is_absolute():
        bzlmod_graph = (ROOT / bzlmod_graph).resolve()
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
    _ensure_root_on_path()
    from tools.audit.sync_toolchains import update_toolchain_files

    changed_paths = [str(p.relative_to(ROOT)) for p in sync_metadata(version_str, ROOT, dry_run=no_write)]
    updates = (
        (write_requirements(deps, dry_run=no_write), REQUIREMENTS_PATH),
        (write_dev_requirements(dev_deps, deps, dry_run=no_write), DEV_REQUIREMENTS_PATH),
        (write_bootstrap_requirements(dev_deps, dry_run=no_write), BOOTSTRAP_REQUIREMENTS_PATH),
        (write_sdk_build_requirements(dev_deps, dry_run=no_write), SDK_BUILD_REQUIREMENTS_PATH),
        (write_openwrt_requirements(deps, dev_deps, dry_run=no_write), OPENWRT_REQUIREMENTS_PATH),
        (update_makefile(deps, dry_run=no_write), MAKEFILE_PATH),
        (update_pyproject(deps, dry_run=no_write), PYPROJECT_PATH),
        (
            update_feeds(
                deps,
                dev_deps=dev_deps,
                dry_run=no_write,
                verify_hashes=check_latest or (not no_write and not skip_network),
            ),
            FEEDS_DIR,
        ),
        (update_toolchain_files(ROOT, MANIFEST_PATH, dry_run=no_write), ROOT / "requirements" / "runtime.toml"),
        (update_workflows(deps, dry_run=no_write), ROOT / ".github" / "workflows"),
    )
    for updated, path in updates:
        rel_str = str(path.relative_to(ROOT))
        if updated and rel_str not in changed_paths:
            changed_paths.append(rel_str)

    fail = bool(check and changed_paths)
    if check and changed_paths:
        print("Out-of-sync dependency files:\n" + "\n".join(f"  {p}" for p in changed_paths))
    if dry_run:
        print(
            "[dry-run] The following files/manifests would be modified:\n" + "\n".join(f"  {p}" for p in changed_paths)
            if changed_paths
            else "[dry-run] All dependency manifests are up to date."
        )
    if check_latest:
        if _print_outdated(
            check_latest_versions(deps, cpp_deps, dev_deps),
            "Outdated dependencies:",
            "All dependencies are up to date.",
        ):
            fail = True
        if _print_outdated(
            check_bzlmod_versions(graph_path=bzlmod_graph),
            "Outdated Bzlmod dependencies:",
            "All Bazel Central Registry dependencies are up to date.",
        ):
            fail = True
        if (
            _print_outdated(check_external_versions(), "External/native-mechanism updates available:")
            and strict_external
        ):
            fail = True
    if fail:
        raise SystemExit(1)


if __name__ == "__main__":
    cli()
