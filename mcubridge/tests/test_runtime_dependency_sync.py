from pathlib import Path

import httpx
import pytest
from packaging.requirements import Requirement
from typer.testing import CliRunner

from tools.audit import (
    print_manifest_group,
    render_requirements,
    sync_runtime_deps,
    sync_toolchains,
)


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
        "# Generated from requirements/runtime.toml; do not edit.\nsample==1.2.3\n"
    )


def test_bazel_python_lock_selection_defaults_to_manifest_pip_entries() -> None:
    manifest = sync_runtime_deps.load_manifest()
    specs = sync_runtime_deps.collect_bazel_pip_specs(manifest.runtime, manifest.dev)
    names = {Requirement(spec).name.lower() for spec in specs}

    assert "pigweed" in names
    assert "mypy-protobuf" in names
    assert "pytest" in names
    assert "ruff" not in names
    assert "pyright" not in names
    assert "nanopb" not in names
    assert "types-protobuf" not in names


def test_tox_does_not_repeat_runtime_or_inherited_lint_dependencies() -> None:
    tox = (sync_runtime_deps.ROOT / "tox.ini").read_text(encoding="utf-8")
    base = tox.split("[testenv:protocol]", maxsplit=1)[0]
    protocol = tox.split("[testenv:protocol]", maxsplit=1)[1].split("[testenv:lint]", maxsplit=1)[0]
    lint = tox.split("[testenv:lint]", maxsplit=1)[1].split("\n[testenv:", maxsplit=1)[0]

    assert "-r requirements/runtime.txt" in base
    for duplicate in ("tenacity==", "pyserial==", "cryptography=="):
        assert duplicate not in base
    assert "black==" not in protocol
    assert "ruff==" not in lint
    assert "black==" not in lint
    assert "flake8==" not in lint


def test_load_manifest_reports_malformed_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest_path = tmp_path / "runtime.toml"
    manifest_path.write_text("invalid toml = [", encoding="utf-8")
    monkeypatch.setattr(sync_runtime_deps, "MANIFEST_PATH", manifest_path)

    with pytest.raises(sync_runtime_deps.ManifestError):
        sync_runtime_deps.load_manifest()


def test_load_manifest_rejects_duplicate_cpp_dependency_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest_path = tmp_path / "runtime.toml"
    manifest_path.write_text(
        """
[[dependency]]
name = "python3"
openwrt = "python3"
pip = ""

[[cpp_dependency]]
name = "flashstorage_samd"
github = "cmaglie/FlashStorage"
version = "1.0.0"

[[cpp_dependency]]
name = "flashstorage_samd"
github = "cmaglie/FlashStorage"
version = "1.0.0"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_runtime_deps, "MANIFEST_PATH", manifest_path)

    with pytest.raises(sync_runtime_deps.ManifestError, match=r"Duplicate C\+\+ dependency names"):
        sync_runtime_deps.load_manifest()


def test_cli_exposes_dry_run_option() -> None:
    result = CliRunner().invoke(sync_runtime_deps.cli, ["--help"])

    assert result.exit_code == 0
    assert "--dry-run" in result.stdout
    assert "--check-latest" in result.stdout
    assert "--bzlmod-graph" in result.stdout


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
    protobuf = next(dep for dep in manifest.runtime if dep["name"] == "protobuf")
    module = (sync_runtime_deps.ROOT / "MODULE.bazel").read_text(encoding="utf-8")
    port_root = sync_runtime_deps.ROOT / "third_party/avr_pigweed_port"
    port_module = (port_root / "MODULE.bazel").read_text(encoding="utf-8")
    port_revision = (port_root / "tools/ci/nanopb_revision.txt").read_text(encoding="utf-8").strip()
    library_properties = (port_root / "arduino/Nanopb/library.properties").read_text(encoding="utf-8")
    installer = sync_runtime_deps.ARDUINO_INSTALL_SCRIPT_PATH.read_text(encoding="utf-8")
    revision = "93550bb52a6216a7396d0a168a42b3a88223d811"

    assert protobuf["pip"] == "protobuf==5.28.3"
    assert not any(dep["name"] == "nanopb" for dep in manifest.runtime)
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


def test_flashstorage_archive_pin_is_synced_to_installer() -> None:
    manifest = sync_runtime_deps.load_manifest()
    flashstorage = next(dep for dep in manifest.cpp if dep["name"] == "flashstorage_samd")
    installer = sync_runtime_deps.ARDUINO_INSTALL_SCRIPT_PATH.read_text(encoding="utf-8")

    assert flashstorage["version"] == "1.0.0"
    assert flashstorage["sha256"] == "2f5a349e1c5dc4ec7f7e22268c0f998af3f471b98ed873abd6e671ac67940e39"
    assert flashstorage["check_latest"] is True
    assert 'FLASH_STORAGE_VERSION="1.0.0"' in installer
    assert f'FLASH_STORAGE_SHA256="{flashstorage["sha256"]}"' in installer
    assert "FlashStorage-${FLASH_STORAGE_VERSION}.zip" in installer
    assert 'install_dependency "FlashStorage"' in installer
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
    protobuf = next(dep for dep in manifest.runtime if dep["name"] == "protobuf")

    def unexpected_fetch_url(
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        attempts: int = 3,
    ) -> httpx.Response:
        pytest.fail(f"unexpected latest-version HTTP request for disabled dependency: {url}")

    monkeypatch.setattr(sync_runtime_deps, "fetch_url_with_retry", unexpected_fetch_url)

    assert protobuf["check_latest"] is False
    assert not sync_runtime_deps.check_latest_versions([protobuf], [])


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


def test_update_tox_dev_deps_makes_tox_consume_generated_manifests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tox_file = tmp_path / "tox.ini"
    tox_file.write_text(
        "[testenv]\ndeps =\n    black==26.0.0\n    mypy-protobuf==5.0.0\n"
        "[testenv:lint]\ndeps =\n    ruff==0.1.0\ncommands =\n    ruff check .\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_runtime_deps, "TOX_PATH", tox_file)

    assert sync_runtime_deps.update_tox_dev_deps([], [])
    updated = tox_file.read_text(encoding="utf-8")
    assert (
        "[testenv]\ndeps =\n    -r requirements/runtime.txt\n    -r requirements/dev.txt\n" in updated
    )
    assert "black==" not in updated
    assert "mypy-protobuf==" not in updated
    assert "ruff==" not in updated
    assert "commands =\n    ruff check ." in updated


def test_generated_requirement_groups_come_from_one_manifest() -> None:
    import tomllib

    data = tomllib.loads(sync_runtime_deps.MANIFEST_PATH.read_text(encoding="utf-8"))
    rendered = render_requirements.render(data)

    assert "tox==4.68.3" in rendered["bootstrap"]
    assert "tox-uv==1.38.1" in rendered["bootstrap"]
    assert "tox==4.68.3" not in rendered["dev"]
    assert "tox-uv==1.38.1" not in rendered["dev"]
    assert "protobuf==5.28.3" in rendered["openwrt"]
    assert "pyright==1.1.414" not in rendered["openwrt"]
    assert "tox-uv==1.38.1" in rendered["bootstrap"]
    assert "esptool==5.7.0" in rendered["dev"]
    assert "twine==7.0.0" in rendered["dev"]
    assert "Cython" not in rendered["sdk-build"]
    assert "cython==3.3.2" in rendered["sdk-build"]
    assert "pdm-backend==2.5.0" in rendered["sdk-build"]
    assert "requirements/ci-" not in rendered["dev"]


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


def test_nanopb_toolchain_is_owned_by_bzlmod_without_duplicate_pip_generator() -> None:
    manifest = sync_runtime_deps.load_manifest()
    runtime = {dep["name"]: dep for dep in manifest.runtime}
    root = sync_runtime_deps.ROOT
    module = (root / "MODULE.bazel").read_text(encoding="utf-8")
    port_module = (root / "third_party/avr_pigweed_port/MODULE.bazel").read_text(encoding="utf-8")

    assert runtime["pigweed"]["pip"] == "pigweed==0.0.24"
    assert runtime["protobuf"]["pip"] == "protobuf==5.28.3"
    assert "nanopb" not in runtime
    assert 'bazel_dep(name = "nanopb", version = "0.4.9.3")' in module
    assert 'bazel_dep(name = "nanopb", version = "0.4.9.3")' in port_module
    assert not any(dep["name"] == "nanopb_core" for dep in manifest.cpp)

    for relative_path in (
        "tox.ini",
        ".github/workflows/build-apk.yml",
        ".github/workflows/publish-packages.yml",
    ):
        assert "nanopb==" not in (root / relative_path).read_text(encoding="utf-8"), relative_path


def test_check_external_versions_accepts_submodule_pin_based_on_latest_main(tmp_path: Path) -> None:
    submodule_path = "third_party/avr_pigweed_port"
    head_path = tmp_path / ".git" / "modules" / submodule_path / "HEAD"
    head_path.parent.mkdir(parents=True)
    latest_sha = "1" * 40
    pinned_sha = "2" * 40
    head_path.write_text(pinned_sha, encoding="utf-8")
    (tmp_path / ".gitmodules").write_text(
        '[submodule "third_party/avr_pigweed_port"]\n'
        "\tpath = third_party/avr_pigweed_port\n"
        "\turl = https://github.com/isantolin/avr_pigweed_port.git\n",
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
    assert outdated == [(f"{submodule_path} (.gitmodules)", pinned_sha[:8], latest_sha[:8])]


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


def testfetch_latest_version_ignores_yanked_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_fetch_url(
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        attempts: int = 3,
    ) -> httpx.Response:
        _ = (url, headers, timeout, attempts)
        return httpx.Response(
            200,
            json={
                "info": {"version": "2.5.0"},
                "releases": {
                    "2.4.0": [{"yanked": False}],
                    "2.5.0": [{"yanked": True, "yanked_reason": "withdrawn"}],
                },
            },
        )

    monkeypatch.setattr(sync_runtime_deps, "fetch_url_with_retry", fake_fetch_url)

    assert sync_runtime_deps.fetch_latest_version("sample-package") == "2.4.0"


def testfetch_bcr_latest_version_skips_yanked_and_prerelease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_fetch_url(
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        attempts: int = 3,
    ) -> httpx.Response:
        _ = (url, headers, timeout, attempts)
        return httpx.Response(
            200,
            json={
                "versions": ["1.0.0", "1.5.0", "2.0.0-rc1", "2.0.0"],
                "yanked_versions": {"2.0.0": "withdrawn"},
            },
        )

    monkeypatch.setattr(sync_runtime_deps, "fetch_url_with_retry", fake_fetch_url)

    assert sync_runtime_deps.fetch_bcr_latest_version("sample_module") == "1.5.0"


def test_check_bzlmod_versions_checks_root_and_submodule_modules(tmp_path: Path) -> None:
    (tmp_path / "MODULE.bazel").write_text(
        'bazel_dep(name = "rules_python", version = "2.5.2")\n'
        'bazel_dep(name = "avr_pigweed_port", version = "0.1.0")\n'
        'bazel_dep(name = "protobuf", version = "36.2")\n',
        encoding="utf-8",
    )
    port_module = tmp_path / "third_party" / "avr_pigweed_port" / "MODULE.bazel"
    port_module.parent.mkdir(parents=True)
    port_module.write_text(
        'bazel_dep(name = "nanopb", version = "0.4.9.3")\nbazel_dep(name = "avr_libstdcpp", version = "0.1.0")\n',
        encoding="utf-8",
    )
    latest_versions = {
        "rules_python": "2.5.3",
        "nanopb": "0.4.9.4",
        "protobuf": "37.0",
        "rules_rust": "0.59.0",
    }

    def fetch_latest(module_name: str) -> str | None:
        return latest_versions.get(module_name)

    graph = tmp_path / "bzlmod-graph.json"
    graph.write_text(
        """
        {
          "key": "<root>",
          "name": "",
          "version": "",
          "dependencies": [
            {
              "key": "rules_python@2.5.2",
              "name": "rules_python",
              "version": "2.5.2",
              "dependencies": [
                {
                  "key": "rules_rust@0.58.0",
                  "name": "rules_rust",
                  "version": "0.58.0",
                  "dependencies": []
                }
              ]
            },
            {
              "key": "nanopb@0.4.9.3",
              "name": "nanopb",
              "version": "0.4.9.3",
              "dependencies": []
            },
            {
              "key": "avr_pigweed_port@_",
              "name": "avr_pigweed_port",
              "version": "_",
              "dependencies": []
            }
          ]
        }
        """,
        encoding="utf-8",
    )

    outdated = sync_runtime_deps.check_bzlmod_versions(
        tmp_path,
        fetch_latest=fetch_latest,
        graph_path=graph,
    )

    assert outdated == [
        ("rules_python (MODULE.bazel)", "2.5.2", "2.5.3"),
        ("nanopb (third_party/avr_pigweed_port/MODULE.bazel)", "0.4.9.3", "0.4.9.4"),
        ("rules_rust (bazel mod graph (resolved graph))", "0.58.0", "0.59.0"),
    ]


def test_check_external_versions_checks_arduino_core_api_and_avr_libstdcpp_git_pins(
    tmp_path: Path,
) -> None:
    arduino_commit = "a" * 40
    avr_stl_commit = "b" * 40
    (tmp_path / "MODULE.bazel").write_text(
        "git_repository(\n"
        '    name = "arduino_core_api",\n'
        '    remote = "https://github.com/arduino/ArduinoCore-API.git",\n'
        f'    commit = "{arduino_commit}",\n'
        '    build_file = "//tools/bazel:arduino_core_api.BUILD",\n'
        ")\n",
        encoding="utf-8",
    )
    stl_module = (
        tmp_path / "third_party" / "avr_pigweed_port" / "tools" / "bazel" / "avr_libstdcpp_module" / "MODULE.bazel"
    )
    stl_module.parent.mkdir(parents=True)
    stl_module.write_text(
        "git_repository(\n"
        '    name = "avr_libstdcpp_source",\n'
        '    remote = "https://github.com/modm-io/avr-libstdcpp.git",\n'
        f'    commit = "{avr_stl_commit}",\n'
        ")\n",
        encoding="utf-8",
    )
    latest = {
        "arduino/ArduinoCore-API": "c" * 40,
        "modm-io/avr-libstdcpp": "d" * 40,
    }

    def fetch_native_commit(repository: str, branch: str) -> str | None:
        assert branch == "master"
        return latest[repository]

    def is_not_ahead(repository: str, ancestor: str, pinned: str) -> bool:
        _ = (repository, ancestor, pinned)
        return False

    outdated = sync_runtime_deps.check_external_versions(
        tmp_path,
        fetch_version=lambda _repo: None,
        fetch_commit=lambda _repo: None,
        is_commit_descendant=is_not_ahead,
        fetch_native_commit=fetch_native_commit,
    )

    assert outdated == [
        ("arduino_core_api (MODULE.bazel)", arduino_commit[:8], latest["arduino/ArduinoCore-API"][:8]),
        (
            "avr_libstdcpp_source (third_party/avr_pigweed_port/tools/bazel/avr_libstdcpp_module/MODULE.bazel)",
            avr_stl_commit[:8],
            latest["modm-io/avr-libstdcpp"][:8],
        ),
    ]


def test_update_feeds_syncs_mapped_dev_dependency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    makefile = tmp_path / "python3-packaging" / "Makefile"
    makefile.parent.mkdir(parents=True)
    makefile.write_text(
        "PKG_VERSION:=26.3\nPKG_HASH:=old-hash\ninclude $(TOPDIR)/feeds/packages/lang/python/pypi.mk\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sync_runtime_deps, "FEEDS_DIR", tmp_path)

    def fake_hash(package_name: str, version: str) -> str:
        assert package_name == "packaging"
        assert version == "26.4"
        return "c4b671c41ddb9bf26e543c37723610d28fb6bf7affc4da17cf048d419d2c062a"

    monkeypatch.setattr(sync_runtime_deps, "fetch_pypi_sdist_hash", fake_hash)
    dev_deps: list[sync_runtime_deps.DevDepEntry] = [
        {
            "name": "packaging",
            "openwrt": "python3-packaging",
            "pip": "packaging==26.4",
            "rationale": "",
            "check_latest": True,
        }
    ]

    assert sync_runtime_deps.update_feeds([], dev_deps=dev_deps, verify_hashes=True)
    updated = makefile.read_text(encoding="utf-8")
    assert "PKG_VERSION:=26.4" in updated
    assert "PKG_HASH:=c4b671c41ddb9bf26e543c37723610d28fb6bf7affc4da17cf048d419d2c062a" in updated


def test_update_feeds_skip_network_mode_updates_versions_without_fetching_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    makefile = tmp_path / "python3-packaging" / "Makefile"
    makefile.parent.mkdir(parents=True)
    makefile.write_text("PKG_VERSION:=26.3\nPKG_HASH:=old-hash\n", encoding="utf-8")
    monkeypatch.setattr(sync_runtime_deps, "FEEDS_DIR", tmp_path)

    def _unexpected_hash(_pkg: str, _ver: str) -> str:
        pytest.fail("network hash lookup should be skipped")

    monkeypatch.setattr(sync_runtime_deps, "fetch_pypi_sdist_hash", _unexpected_hash)
    dev_deps: list[sync_runtime_deps.DevDepEntry] = [
        {
            "name": "packaging",
            "openwrt": "python3-packaging",
            "pip": "packaging==26.4",
            "rationale": "",
            "check_latest": True,
        }
    ]

    assert sync_runtime_deps.update_feeds([], dev_deps=dev_deps, verify_hashes=False)
    updated = makefile.read_text(encoding="utf-8")
    assert "PKG_VERSION:=26.4" in updated
    assert "PKG_HASH:=old-hash" in updated


def test_manifest_explicitly_monitors_selected_development_dependencies() -> None:
    manifest = sync_runtime_deps.load_manifest()
    monitored = {dep["name"]: dep for dep in manifest.dev}
    for name in ("openwrt-luci-rpc", "dirty-equals", "esprima"):
        assert monitored[name]["check_latest"] is True
    assert monitored["packaging"].get("openwrt") == "python3-packaging"


def test_check_bzlmod_versions_enforces_pigweed_protobuf_compatibility_pin(tmp_path: Path) -> None:
    (tmp_path / "MODULE.bazel").write_text(
        'bazel_dep(name = "protobuf", version = "37.0")\n',
        encoding="utf-8",
    )

    outdated = sync_runtime_deps.check_bzlmod_versions(
        tmp_path,
        fetch_latest=lambda _module: "38.0",
    )

    assert len(outdated) == 1
    assert outdated[0][0].startswith("protobuf (MODULE.bazel; Pigweed 247492d08e49")
    assert outdated[0][1:] == ("37.0", "36.2")


def testread_module_graph_versions_recurses_transitive_nodes(tmp_path: Path) -> None:
    graph = tmp_path / "bzlmod-graph.json"
    graph.write_text(
        """
        {
          "key": "<root>",
          "name": "",
          "version": "",
          "dependencies": [
            {
              "key": "rules_cc@0.2.30",
              "name": "rules_cc",
              "version": "0.2.30",
              "dependencies": [
                {
                  "key": "protobuf@36.2",
                  "name": "protobuf",
                  "version": "36.2",
                  "dependencies": []
                }
              ]
            },
            {
              "key": "local_git_module@_",
              "name": "local_git_module",
              "version": "_",
              "dependencies": []
            }
          ]
        }
        """,
        encoding="utf-8",
    )

    assert sync_runtime_deps.read_module_graph_versions(graph) == [
        ("protobuf", "36.2"),
        ("rules_cc", "0.2.30"),
    ]


def testread_module_graph_versions_rejects_malformed_graph(tmp_path: Path) -> None:
    graph = tmp_path / "bzlmod-graph.json"
    graph.write_text("{not-json", encoding="utf-8")

    with pytest.raises(sync_runtime_deps.ManifestError, match="Cannot read Bazel module graph"):
        sync_runtime_deps.read_module_graph_versions(graph)


def test_toolchain_versions_are_synchronized_from_runtime_manifest(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "requirements" / "runtime.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        '[toolchain.bazel]\nversion = "9.4.0"\n'
        '[toolchain.bazelisk]\nversion = "1.32.0"\n'
        '[toolchain.buf]\nversion = "1.76.0"\n'
        '[toolchain.arduino_cli]\nversion = "1.7.0"\nsha256 = "arduino-hash"\n'
        '[toolchain.esp32_core]\nversion = "4.1.0"\n'
        '[toolchain.bloaty]\ntag = "version:2@new-tag"\nsha256 = "bloaty-hash"\n',
        encoding="utf-8",
    )
    files = {
        ".bazelversion": "9.3.3\n",
        ".github/workflows/ci.yml": "steps:\n          bazelisk-version: 1.31.0\n",
        ".github/actions/setup-buf/action.yml": 'inputs:\n  version:\n    default: "1.75.0"\n',
        "tools/ci/install_arduino_cli.sh": 'readonly VERSION="1.6.0"\nreadonly SHA256="old"\n',
        "tools/ci/install_espressif_core.sh": 'ESP32_CORE_VERSION="${ESP32_CORE_VERSION:-4.0.0}"\n',
        "tools/ci/install_bloaty.sh": 'readonly BLOATY_TAG="old"\nreadonly SHA256="old"\n',
    }
    for relative, content in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    assert sync_toolchains.update_toolchain_files(tmp_path, manifest)
    assert (tmp_path / ".bazelversion").read_text(encoding="utf-8") == "9.4.0\n"
    assert "bazelisk-version: 1.32.0" in (
        tmp_path / ".github/workflows/ci.yml"
    ).read_text(encoding="utf-8")
    assert 'default: "1.76.0"' in (
        tmp_path / ".github/actions/setup-buf/action.yml"
    ).read_text(encoding="utf-8")
    arduino = (tmp_path / "tools/ci/install_arduino_cli.sh").read_text(
        encoding="utf-8"
    )
    assert 'readonly VERSION="1.7.0"' in arduino
    assert 'readonly SHA256="arduino-hash"' in arduino
    assert 'ESP32_CORE_VERSION="${ESP32_CORE_VERSION:-4.1.0}"' in (
        tmp_path / "tools/ci/install_espressif_core.sh"
    ).read_text(encoding="utf-8")
    bloaty = (tmp_path / "tools/ci/install_bloaty.sh").read_text(encoding="utf-8")
    assert 'readonly BLOATY_TAG="version:2@new-tag"' in bloaty
    assert 'readonly SHA256="bloaty-hash"' in bloaty


def test_ci_apt_groups_are_derived_from_runtime_manifest() -> None:
    import tomllib

    manifest = tomllib.loads(
        sync_runtime_deps.MANIFEST_PATH.read_text(encoding="utf-8")
    )
    assert print_manifest_group.get_group_values(manifest, "apt", "static-analysis") == [
        "clang-tidy",
        "cppcheck",
    ]
    assert print_manifest_group.get_group_values(manifest, "apt", "fleet-mesh") == [
        "avr-libc",
        "gcc-avr",
        "libgcrypt20",
        "libpixman-1-0",
        "libsdl2-2.0-0",
        "libslirp0",
    ]
    assert "build-essential" in print_manifest_group.get_group_values(
        manifest, "apt", "gateway-build"
    )
    assert "unzip" in print_manifest_group.get_group_values(manifest, "apt", "publish")
    assert print_manifest_group.get_group_values(manifest, "apt", "tox") == ["libreadline-dev"]
    assert print_manifest_group.get_group_values(manifest, "arduino-core", "avr") == [
        "arduino:avr@1.8.6"
    ]
    assert print_manifest_group.get_group_values(manifest, "arduino-library", "wifinina") == [
        "WiFiNINA@2.1.1"
    ]
