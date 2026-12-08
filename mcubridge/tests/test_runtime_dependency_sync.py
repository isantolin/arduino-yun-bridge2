from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from tools.audit import sync_runtime_deps


def test_write_requirements_dry_run_does_not_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requirements_path = tmp_path / "runtime.txt"
    monkeypatch.setattr(sync_runtime_deps, "REQUIREMENTS_PATH", requirements_path)
    deps: list[sync_runtime_deps.DepEntry] = [
        {
            "name": "sample",
            "openwrt": "python3-sample",
            "pip": "sample==1.2.3",
            "check_latest": False,
            "gateway": False,
            "edge": True,
        }
    ]

    assert sync_runtime_deps.write_requirements(deps, dry_run=True)
    assert not requirements_path.exists()
    assert sync_runtime_deps.write_requirements(deps)
    assert requirements_path.read_text(encoding="utf-8") == (
        "# Generated via tools/audit/sync_runtime_deps.py; do not edit.\nsample==1.2.3\n"
    )


def test_load_manifest_reports_malformed_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest_path = tmp_path / "runtime.toml"
    manifest_path.write_text("invalid toml = [", encoding="utf-8")
    monkeypatch.setattr(sync_runtime_deps, "MANIFEST_PATH", manifest_path)

    with pytest.raises(sync_runtime_deps.ManifestError):
        sync_runtime_deps.load_manifest()


def test_cli_exposes_dry_run_option() -> None:
    result = CliRunner().invoke(sync_runtime_deps.cli, ["--help"])

    assert result.exit_code == 0
    assert "--dry-run" in result.stdout
    assert "--check-latest" in result.stdout


def test_etl_is_absent_from_runtime_build_and_ci_dependencies() -> None:
    manifest = sync_runtime_deps.load_manifest()
    workflow = (sync_runtime_deps.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    installer_sync = sync_runtime_deps.ROOT / "tools/audit/sync_runtime_deps.py"
    checker = sync_runtime_deps.ROOT / "tools/ci/check_avr_pigweed_upstream_only.sh"

    assert not any("etl" in dep["name"].lower() for dep in manifest.cpp)
    assert "ETL_VERSION" not in installer_sync.read_text(encoding="utf-8")
    assert "Embedded Template Library ETL" not in workflow
    checker_text = checker.read_text(encoding="utf-8")
    assert "ETL" in checker_text
    assert '"${PORT_ROOT}"' in checker_text
    assert '"${ROOT_DIR}/mcubridge-gateway-cpp/src"' in checker_text
    assert "Embedded_Template_Library" in checker_text


def test_nanopb_c_runtime_is_owned_by_avr_port_bzlmod() -> None:
    manifest = sync_runtime_deps.load_manifest()
    nanopb_generator = next(dep for dep in manifest.runtime if dep["name"] == "nanopb")
    protobuf = next(dep for dep in manifest.runtime if dep["name"] == "protobuf")
    module = (sync_runtime_deps.ROOT / "MODULE.bazel").read_text(encoding="utf-8")
    port_root = sync_runtime_deps.ROOT / "third_party/avr_pigweed_port"
    port_module = (port_root / "MODULE.bazel").read_text(encoding="utf-8")
    port_revision = (port_root / "tools/ci/nanopb_revision.txt").read_text(encoding="utf-8").strip()
    library_properties = (port_root / "arduino/Nanopb/library.properties").read_text(encoding="utf-8")
    installer = sync_runtime_deps.ARDUINO_INSTALL_SCRIPT_PATH.read_text(encoding="utf-8")
    revision = "93550bb52a6216a7396d0a168a42b3a88223d811"

    assert nanopb_generator["pip"] == "nanopb==0.4.9.1"
    assert protobuf["pip"] == "protobuf==5.28.3"
    assert not nanopb_generator["check_latest"]
    assert revision in module
    assert revision in port_module
    assert port_revision == revision
    assert "version=0.4.9.3" in library_properties
    assert "for library in PigweedAVR Nanopb" in installer
    assert "install_nanopb_core" not in installer
    assert "NANOPB_CORE_FILES" not in installer
    assert not any(dep["name"] == "nanopb_core" for dep in manifest.cpp)
    assert not sync_runtime_deps.update_cpp_install_script(manifest.cpp, dry_run=True)


def test_wolfssl_archive_pin_is_synced_to_installer() -> None:
    manifest = sync_runtime_deps.load_manifest()
    wolfssl = next(dep for dep in manifest.cpp if dep["name"] == "wolfssl")
    installer = sync_runtime_deps.ARDUINO_INSTALL_SCRIPT_PATH.read_text(encoding="utf-8")

    assert wolfssl["version"] == "5.8.4"
    assert wolfssl["sha256"] == "a3199eb282afdff6ed7ee438a175842a8c425a4264022019153e430def20ef96"
    assert wolfssl["check_latest"] is True
    assert f'WOLFSSL_VERSION="{wolfssl["version"]}"' in installer
    assert f'WOLFSSL_SHA256="{wolfssl["sha256"]}"' in installer
    assert "wolfssl-${WOLFSSL_VERSION}.zip" in installer
    assert not sync_runtime_deps.update_cpp_install_script(manifest.cpp, dry_run=True)


def test_check_latest_versions_detects_enabled_cpp_dependency_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = sync_runtime_deps.load_manifest()
    wolfssl = next(dep for dep in manifest.cpp if dep["name"] == "wolfssl")
    latest_versions = {
        "wolfSSL/Arduino-wolfSSL": "5.8.5",
    }
    requested_urls: list[str] = []

    def fake_fetch_url(
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        attempts: int = 3,
    ) -> httpx.Response:
        requested_urls.append(url)
        repository = url.removeprefix("https://api.github.com/repos/").removesuffix("/releases/latest")
        return httpx.Response(200, json={"tag_name": latest_versions[repository]})

    monkeypatch.setattr(sync_runtime_deps, "fetch_url_with_retry", fake_fetch_url)

    outdated = sync_runtime_deps.check_latest_versions([], [wolfssl])

    assert requested_urls == [
        "https://api.github.com/repos/wolfSSL/Arduino-wolfSSL/releases/latest",
    ]
    assert outdated == [
        ("wolfssl", "5.8.4", "5.8.5"),
    ]


def test_check_latest_versions_skips_disabled_runtime_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = sync_runtime_deps.load_manifest()
    nanopb = next(dep for dep in manifest.runtime if dep["name"] == "nanopb")

    def unexpected_fetch_url(
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        attempts: int = 3,
    ) -> httpx.Response:
        pytest.fail(f"unexpected latest-version HTTP request for disabled dependency: {url}")

    monkeypatch.setattr(sync_runtime_deps, "fetch_url_with_retry", unexpected_fetch_url)

    assert nanopb["check_latest"] is False
    assert not sync_runtime_deps.check_latest_versions([nanopb], [])


def test_main_dry_run_reports_up_to_date_when_no_changes() -> None:
    result = CliRunner().invoke(sync_runtime_deps.cli, ["--dry-run"])

    assert result.exit_code == 0
    assert "[dry-run] All dependency manifests are up to date." in result.stdout


def test_update_workflows_preserves_action_inputs_and_updates_literal_pins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflows_dir = tmp_path / ".github" / "workflows"
    actions_dir = tmp_path / ".github" / "actions" / "setup-protoc"
    workflows_dir.mkdir(parents=True)
    actions_dir.mkdir(parents=True)

    action_file = actions_dir / "action.yml"
    action_file.write_text(
        'PROTOC_VERSION="${{ inputs.version }}"\n',
        encoding="utf-8",
    )
    workflow_file = workflows_dir / "ci.yml"
    workflow_file.write_text(
        "PROTOC_VERSION=35.0\nprotobuf==7.35.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_runtime_deps, "ROOT", tmp_path)

    deps: list[sync_runtime_deps.DepEntry] = [
        {
            "name": "protobuf",
            "openwrt": "python3-protobuf",
            "pip": "protobuf==7.36.2",
            "check_latest": True,
            "gateway": True,
            "edge": True,
        }
    ]
    assert sync_runtime_deps.update_workflows(deps)

    assert action_file.read_text(encoding="utf-8") == 'PROTOC_VERSION="${{ inputs.version }}"\n'
    assert workflow_file.read_text(encoding="utf-8") == "PROTOC_VERSION=36.2\nprotobuf==7.36.2\n"


def test_update_tox_dev_deps_syncs_pinned_versions_without_prefix_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tox_file = tmp_path / "tox.ini"
    tox_file.write_text(
        "deps =\n    protobuf==1.0.0\n    mypy-protobuf==5.0.0\n    types-protobuf==7.30.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_runtime_deps, "TOX_PATH", tox_file)

    dev_deps: list[sync_runtime_deps.DevDepEntry] = [
        {"name": "mypy-protobuf", "pip": "mypy-protobuf==5.1.0", "rationale": "", "check_latest": True},
        {"name": "types-protobuf", "pip": "types-protobuf==7.35.1", "rationale": "", "check_latest": True},
    ]
    runtime_deps: list[sync_runtime_deps.DepEntry] = [
        {
            "name": "protobuf",
            "openwrt": "python3-protobuf",
            "pip": "protobuf==7.36.2",
            "check_latest": True,
            "gateway": True,
            "edge": True,
        },
    ]

    assert sync_runtime_deps.update_tox_dev_deps(dev_deps, runtime_deps)
    expected = "deps =\n    protobuf==7.36.2\n    mypy-protobuf==5.1.0\n    types-protobuf==7.35.1\n"
    assert tox_file.read_text(encoding="utf-8") == expected


def test_sync_runtime_deps_user_agent_reflects_ecosystem_version() -> None:
    expected_version = sync_runtime_deps.VERSION_PATH.read_text(encoding="utf-8").strip()
    assert expected_version == sync_runtime_deps.ECOSYSTEM_VERSION
    assert f"McuBridge-DepsSync/{expected_version}" == sync_runtime_deps.USER_AGENT


def test_sync_metadata_updates_only_version_tokens(tmp_path: Path) -> None:
    files = {
        "pyproject.toml": '[project]\nversion = "1.0.0"\ndescription = "keep"\n',
        "mcubridge/mcubridge/__init__.py": '__version__ = "1.0.0"\nOTHER = "1.0.0"\n',
        "mcubridge/Makefile": "PKG_VERSION:=1.0.0\nOTHER:=keep\n",
        "luci-app-mcubridge/Makefile": "PKG_VERSION:=1.0.0\n",
        "mcubridge-library-arduino/library.properties": "version=1.0.0\nname=Bridge\n",
        "MODULE.bazel": (
            'module(\n    name = "arduino_yun_bridge2",\n    version = "1.0.0",\n)\n'
            'bazel_dep(name = "pigweed", version = "0.0.24")\n'
        ),
    }
    for relative_path, content in files.items():
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    changed_dry = sync_runtime_deps.sync_metadata("2.3.4", tmp_path, dry_run=True)
    assert {path.relative_to(tmp_path).as_posix() for path in changed_dry} == set(files)
    assert 'version = "1.0.0"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")

    changed = sync_runtime_deps.sync_metadata("2.3.4", tmp_path)
    assert {path.relative_to(tmp_path).as_posix() for path in changed} == set(files)
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == (
        '[project]\nversion = "2.3.4"\ndescription = "keep"\n'
    )
    assert (tmp_path / "mcubridge/mcubridge/__init__.py").read_text(encoding="utf-8") == (
        '__version__ = "2.3.4"\nOTHER = "1.0.0"\n'
    )
    assert (tmp_path / "MODULE.bazel").read_text(encoding="utf-8") == (
        'module(\n    name = "arduino_yun_bridge2",\n    version = "2.3.4",\n)\n'
        'bazel_dep(name = "pigweed", version = "0.0.24")\n'
    )

    with pytest.raises(ValueError, match="Invalid ecosystem version"):
        sync_runtime_deps.sync_metadata("not_a_pep440_version!", tmp_path)


def test_check_latest_versions_enforces_pigweed_constraints() -> None:
    pigweed_dep: sync_runtime_deps.DepEntry = {
        "name": "pigweed",
        "openwrt": "python3-pigweed",
        "pip": "pigweed==0.0.24",
        "check_latest": False,
        "gateway": True,
        "edge": True,
    }
    deps_violating: list[sync_runtime_deps.DepEntry] = [
        pigweed_dep,
        {
            "name": "protobuf",
            "openwrt": "python3-protobuf",
            "pip": "protobuf==7.36.2",
            "check_latest": True,
            "gateway": True,
            "edge": True,
        },
    ]
    outdated = sync_runtime_deps.check_latest_versions(deps_violating)
    assert any("violates authoritative Pigweed requirement" in item[0] for item in outdated)

    deps_satisfying: list[sync_runtime_deps.DepEntry] = [
        pigweed_dep,
        {
            "name": "protobuf",
            "openwrt": "python3-protobuf",
            "pip": "protobuf==5.28.3",
            "check_latest": True,
            "gateway": True,
            "edge": True,
        },
    ]
    outdated_satisfying = sync_runtime_deps.check_latest_versions(deps_satisfying)
    assert not any("violates authoritative Pigweed requirement" in item[0] for item in outdated_satisfying)


def test_nanopb_toolchain_versions_match_pigweed_compatibility_set() -> None:
    manifest = sync_runtime_deps.load_manifest()
    runtime = {dep["name"]: dep for dep in manifest.runtime}

    assert runtime["pigweed"]["pip"] == "pigweed==0.0.24"
    assert runtime["protobuf"]["pip"] == "protobuf==5.28.3"
    assert runtime["nanopb"]["pip"] == "nanopb==0.4.9.1"
    assert not runtime["nanopb"]["check_latest"]
    assert not any(dep["name"] == "nanopb_core" for dep in manifest.cpp)

    nanopb_requirement = runtime["nanopb"]["pip"]
    tox_config = sync_runtime_deps.ROOT / "tox.ini"
    assert nanopb_requirement in tox_config.read_text(encoding="utf-8"), str(tox_config)

    standalone_bootstrap_paths = (
        sync_runtime_deps.ROOT / ".github/workflows/build-apk.yml",
        sync_runtime_deps.ROOT / ".github/workflows/publish-packages.yml",
    )
    for path in standalone_bootstrap_paths:
        assert nanopb_requirement in path.read_text(encoding="utf-8"), str(path)


def test_check_external_versions_accepts_submodule_pin_based_on_latest_main(tmp_path: Path) -> None:
    submodule_path = "third_party/avr_pigweed_port"
    head_path = tmp_path / ".git" / "modules" / submodule_path / "HEAD"
    head_path.parent.mkdir(parents=True)
    latest_sha = "1" * 40
    pinned_sha = "2" * 40
    head_path.write_text(pinned_sha, encoding="utf-8")
    (tmp_path / ".gitmodules").write_text(
        '[submodule "third_party/avr_pigweed_port"]\\n'
        "\\tpath = third_party/avr_pigweed_port\\n"
        "\\turl = https://github.com/isantolin/avr_pigweed_port.git\\n",
        encoding="utf-8",
    )

    def _latest_commit(repository: str) -> str:
        assert repository == "isantolin/avr_pigweed_port"
        return latest_sha

    def _contains_latest_main(repository: str, ancestor: str, commit: str) -> bool:
        assert repository == "isantolin/avr_pigweed_port"
        assert ancestor == latest_sha
        assert commit == pinned_sha
        return True

    current = sync_runtime_deps.check_external_versions(
        tmp_path,
        fetch_commit=_latest_commit,
        is_commit_descendant=_contains_latest_main,
    )
    assert not current

    def _is_divergent(repository: str, ancestor: str, commit: str) -> bool:
        _ = (repository, ancestor, commit)
        return False

    outdated = sync_runtime_deps.check_external_versions(
        tmp_path,
        fetch_commit=_latest_commit,
        is_commit_descendant=_is_divergent,
    )
    assert outdated == [
        (f"{submodule_path} (.gitmodules)", pinned_sha[:8], latest_sha[:8])
    ]


def test_check_external_versions_reports_native_mechanism_updates(tmp_path: Path) -> None:
    (tmp_path / "requirements").mkdir(parents=True)
    (tmp_path / "requirements" / "runtime.toml").write_text(
        '[toolchain.renode]\nversion = "1.17.0+20261025git04cafbb29"\n',
        encoding="utf-8",
    )
    (tmp_path / "tools" / "ci").mkdir(parents=True)
    (tmp_path / "tools" / "ci" / "install_arduino_cli.sh").write_text('VERSION="1.5.1"\n', encoding="utf-8")
    (tmp_path / "tools" / "ci" / "install_espressif_core.sh").write_text(
        'ESP32_CORE_VERSION="${ESP32_CORE_VERSION:-4.0.0}"\n', encoding="utf-8"
    )
    (tmp_path / "MODULE.bazel").write_text('bazel_dep(name = "rules_cc", version = "0.1.1")\n', encoding="utf-8")

    latest_map = {
        "renode/renode": "v1.17.1",
        "arduino/arduino-cli": "v1.6.0",
        "espressif/arduino-esp32": "4.0.1",
        "bazelbuild/rules_cc": "0.2.29",
    }

    def _no_commit(_repo: str) -> str | None:
        return None

    outdated = sync_runtime_deps.check_external_versions(
        tmp_path,
        fetch_version=latest_map.get,
        fetch_commit=_no_commit,
    )
    labels = {item[0] for item in outdated}
    assert "toolchain.renode (runtime.toml)" in labels
    assert "arduino-cli (install_arduino_cli.sh)" in labels
    assert "esp32:esp32 (install_espressif_core.sh)" in labels
    assert "rules_cc (MODULE.bazel)" in labels
