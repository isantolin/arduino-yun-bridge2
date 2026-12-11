"""Macro wrapping Pigweed's pw_py_test to execute pytest cleanly inside Bazel."""

load("@pigweed//pw_build:python.bzl", "pw_py_test")

def bridge_pytest_test(
        *,
        name,
        tests,
        srcs = [],
        data = [],
        deps = [],
        extra_args = [],
        **kwargs):
    runner = Label("//tools/testing:pytest_runner.py")
    pyproject = Label("//:pyproject.toml")
    all_srcs = list(srcs)
    for src in tests:
        if src not in all_srcs:
            all_srcs.append(src)
    if runner not in all_srcs:
        all_srcs.append(runner)

    all_data = list(data)
    if pyproject not in all_data:
        all_data.append(pyproject)

    default_deps = [
        Label("@bridge_pypi//pytest"),
        Label("@bridge_pypi//pytest_asyncio"),
        Label("@bridge_pypi//pytest_mock"),
        Label("@bridge_pypi//pytest_timeout"),
    ]
    all_deps = list(deps)
    for dep in default_deps:
        if dep not in all_deps:
            all_deps.append(dep)

    args = [
        "-c",
        "$(rootpath //:pyproject.toml)",
        "-o",
        "addopts=-ra -vv --timeout=60 --timeout_method=thread -p no:platformdirs -p no:cacheprovider",
        "-o",
        "pythonpath=",
        "-o",
        "filterwarnings=error",
        "-W",
        "ignore::pytest.PytestExperimentalApiWarning",
    ] + list(extra_args) + ["$(rootpath " + t + ")" for t in tests]

    pw_py_test(
        name = name,
        srcs = all_srcs,
        main = runner,
        args = args,
        data = all_data,
        deps = all_deps,
        legacy_create_init = False,
        **kwargs
    )
