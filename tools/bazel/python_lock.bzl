"""Repository rule resolving Bazel PyPI dependencies directly from requirements/runtime.toml."""

_UV_VERSION = "0.13.14"
_UV_RELEASES = {
    ("linux", "amd64"): (
        "uv-x86_64-unknown-linux-gnu",
        "7102a7a85acbd33cd847451ead0b1e955ce28029e17ddb6bcc2bbc35f8fa2595",
        "x86_64-manylinux_2_28",
    ),
    ("linux", "x86_64"): (
        "uv-x86_64-unknown-linux-gnu",
        "7102a7a85acbd33cd847451ead0b1e955ce28029e17ddb6bcc2bbc35f8fa2595",
        "x86_64-manylinux_2_28",
    ),
    ("linux", "aarch64"): (
        "uv-aarch64-unknown-linux-gnu",
        "491d65a789c851fd4c05d7bcd053086bcfd0c949f4bacf80dff267da2d2b16bc",
        "aarch64-manylinux_2_28",
    ),
    ("linux", "arm64"): (
        "uv-aarch64-unknown-linux-gnu",
        "491d65a789c851fd4c05d7bcd053086bcfd0c949f4bacf80dff267da2d2b16bc",
        "aarch64-manylinux_2_28",
    ),
}

def _extract_requirements(toml_content):
    section = ""
    current_spec = ""
    bazel_enabled = True
    specs = []

    for raw_line in toml_content.splitlines() + ["[[end_of_manifest]]"]:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("["):
            if current_spec and bazel_enabled:
                specs.append(current_spec)
            section = line
            current_spec = ""
            bazel_enabled = True
            continue

        if section not in ("[[dependency]]", "[[dev_dependency]]"):
            continue

        key, sep, rhs = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = rhs.split("#")[0].strip()

        if key == "pip":
            current_spec = value.strip('"').strip("'")
        elif key == "bazel":
            if value not in ("true", "false"):
                fail("Invalid bazel flag for dependency {}".format(current_spec or "(unnamed)"))
            bazel_enabled = value == "true"

    return specs

def _bridge_pip_lock_impl(rctx):
    toml_content = rctx.read(rctx.attr.manifest)
    specs = _extract_requirements(toml_content)
    if not specs:
        fail("No pip dependencies parsed from {}".format(rctx.attr.manifest))

    os_key = ("linux" if "linux" in rctx.os.name else rctx.os.name, rctx.os.arch)
    release = _UV_RELEASES.get(os_key)
    uv_platform = release[2] if release else "x86_64-manylinux_2_28"

    if release:
        archive_stem, sha256, _ = release
        url = "https://github.com/astral-sh/uv/releases/download/{}/{}.tar.gz".format(_UV_VERSION, archive_stem)
        rctx.download_and_extract(
            url = url,
            sha256 = sha256,
            stripPrefix = archive_stem,
            output = "_uv_bin",
        )
        uv_exec = str(rctx.path("_uv_bin/uv"))
    else:
        host_uv = rctx.which("uv")
        if not host_uv:
            fail("Unsupported host platform {} for pinned uv binary and no host uv in PATH".format(os_key))
        uv_exec = str(host_uv)

    rctx.file("requirements.in", "\n".join(specs) + "\n")
    exclude_newer = rctx.os.environ.get("UV_EXCLUDE_NEWER", "").strip()
    compile_cmd = [
        uv_exec,
        "pip",
        "compile",
        "--generate-hashes",
        "--python-version",
        rctx.attr.python_version,
        "--python-platform",
        uv_platform,
        "--no-header",
        "--no-cache",
    ]
    if exclude_newer:
        compile_cmd.extend(["--exclude-newer", exclude_newer])
    compile_cmd.extend([
        "--output-file",
        "requirements.txt",
        "requirements.in",
    ])
    res = rctx.execute(
        compile_cmd,
        environment = {"HOME": str(rctx.path("."))},
    )
    if res.return_code != 0:
        fail("uv pip compile failed (exit {}):\n{}\n{}".format(res.return_code, res.stdout, res.stderr))

    rctx.delete("_uv_bin")
    rctx.delete("requirements.in")
    rctx.file("BUILD.bazel", 'exports_files(["requirements.txt"])\n')

    if hasattr(rctx, "repo_metadata"):
        return rctx.repo_metadata(reproducible = True)
    return {
        "manifest": rctx.attr.manifest,
        "name": rctx.attr.name,
        "python_version": rctx.attr.python_version,
    }

bridge_pip_lock = repository_rule(
    implementation = _bridge_pip_lock_impl,
    environ = ["UV_EXCLUDE_NEWER"],
    attrs = {
        "manifest": attr.label(
            mandatory = True,
            doc = "Canonical runtime.toml manifest to compile PyPI hashes from.",
        ),
        "python_version": attr.string(
            default = "3.14",
            doc = "Target Python major.minor version matching rules_python.",
        ),
    },
    doc = "Compiles hashed Bazel Python requirements in external cache directly from requirements/runtime.toml.",
)
