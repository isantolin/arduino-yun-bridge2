"""Macro wrapping Pigweed's pw_py_test to execute pytest cleanly inside Bazel."""

load("@pigweed//pw_build:python.bzl", "pw_py_test")

_DEFAULT_DEPS = [
    Label("@bridge_pypi//pytest"),
    Label("@bridge_pypi//pytest_asyncio"),
    Label("@bridge_pypi//pytest_mock"),
    Label("@bridge_pypi//pytest_timeout"),
]

_BASE_ARGS = [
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
]

def bridge_pytest_test(*, name, tests, srcs = [], data = [], deps = [], extra_args = [], **kwargs):
    runner = Label("//tools/testing:pytest_runner.py")
    pyproject = Label("//:pyproject.toml")
    all_srcs = list(srcs) + [t for t in tests if t not in srcs]
    if runner not in all_srcs:
        all_srcs.append(runner)
    all_data = list(data) + ([pyproject] if pyproject not in data else [])
    all_deps = list(deps) + [d for d in _DEFAULT_DEPS if d not in deps]
    args = _BASE_ARGS + list(extra_args) + ["$(rootpath " + t + ")" for t in tests]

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
