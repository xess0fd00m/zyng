"""Unit tests for zyng.scaffold (hermetic, no subprocess, no compiler)."""

from __future__ import annotations

import os
import runpy
import sys
import sysconfig
import types
from pathlib import Path

import pytest
import tomlkit

from zyng import scaffold


# --- file-set rendering -----------------------------------------------------

EXPECTED_FILES = [
    "pyproject.toml",
    "setup.py",
    ".gitignore",
    "README.md",
    "include/.gitkeep",
    "lib/.gitkeep",
    "src/demo/__init__.py",
    "src/demo/py.typed",
    "src/demo/_core.pyx",
    "src/demo/_core.pyi",
    "tests/test_core.py",
]


def test_render_project_file_set(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")

    for rel in EXPECTED_FILES:
        assert (tmp_path / rel).is_file(), f"missing {rel}"

    assert not (tmp_path / "conanfile.txt").exists(), "conanfile.txt must never be scaffolded"
    assert not (tmp_path / ".zyng").exists(), ".zyng/ must never be scaffolded"


def test_pyproject_parses_and_has_tool_zyng(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    data = tomlkit.parse((tmp_path / "pyproject.toml").read_text())

    bs = data["build-system"]
    assert bs["build-backend"] == "setuptools.build_meta"
    assert "backend-path" not in bs
    assert "setuptools>=77" in bs["requires"]
    assert "cython>=3.1" in bs["requires"]
    assert "ziglang>=0.13" in bs["requires"]
    assert not any("conan" in r.lower() for r in bs["requires"])

    zyng = data["tool"]["zyng"]
    assert zyng["package"] == "demo"
    assert "modules" not in zyng  # every .pyx is compiled
    assert zyng["c-dependencies"] == []
    assert "with_c" not in zyng

    assert data["project"]["requires-python"] == ">=3.11"

    dev = data["dependency-groups"]["dev"]
    assert not any(d.startswith("conan") for d in dev), "conan must not be in dev deps"


def test_generated_setup_py_compiles(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    src = (tmp_path / "setup.py").read_text()
    compile(src, str(tmp_path / "setup.py"), "exec")


def _run_setup(root: Path, monkeypatch, platform_name: str = "linux", env=None, suffix=None):
    """Execute the generated setup.py against fake setuptools/Cython.

    Returns what it passed to ``setup()``, the compiler environment it set and
    the sysconfig variables it left behind.
    """
    captured: dict = {}
    setuptools = types.ModuleType("setuptools")
    setuptools.Extension = lambda name, sources, **kw: {"name": name, "sources": sources, **kw}
    setuptools.find_packages = lambda where: ["demo"]
    setuptools.setup = lambda **kw: captured.update(kw)
    build = types.ModuleType("Cython.Build")
    build.cythonize = lambda extensions, **kw: extensions
    monkeypatch.setitem(sys.modules, "setuptools", setuptools)
    monkeypatch.setitem(sys.modules, "Cython", types.ModuleType("Cython"))
    monkeypatch.setitem(sys.modules, "Cython.Build", build)

    suffix = suffix or ".cpython-311-x86_64-linux-gnu.so"
    config = {"CFLAGS": "-flto=auto", "LDFLAGS": "-bad", "EXT_SUFFIX": suffix}
    monkeypatch.setattr(sysconfig, "get_config_vars", lambda *a: config)
    monkeypatch.setattr(sysconfig, "get_config_var", config.get)
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    environ = {"ZYNG_ZIG": "/opt/zig dir/zig", **(env or {})}
    monkeypatch.setattr(os, "environ", environ)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", platform_name)
        runpy.run_path(str(root / "setup.py"))
    return captured, environ, config


@pytest.fixture
def demo(tmp_path: Path) -> Path:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    return tmp_path


def test_setup_py_compiles_with_zig_for_a_portable_linux_target(demo, monkeypatch) -> None:
    captured, env, config = _run_setup(demo, monkeypatch, env={"CFLAGS": "-O3"})
    zig = '"/opt/zig dir/zig"'  # quoted: setuptools splits these like a shell
    assert env["CC"] == zig + " cc -target x86_64-linux-gnu.2.28"
    assert env["CXX"] == zig + " c++ -target x86_64-linux-gnu.2.28"
    assert env["LDSHARED"].startswith(env["CC"] + " -shared")
    assert env["AR"] == zig + " ar"
    assert env["ARFLAGS"] == "rcs"
    assert env["CFLAGS"] == "-O2 -DNDEBUG -O3"
    assert captured["options"]["bdist_wheel"] == {"plat_name": "manylinux_2_28_x86_64"}
    assert env["CXXFLAGS"] == env["CFLAGS"]  # what setuptools reads for C++
    # the host Python's own (often gcc-only) flags are dropped
    assert config["CFLAGS"] == config["LDFLAGS"] == ""


def test_cxxflags_replace_cflags_for_cpp_and_debug_info_is_kept(demo, monkeypatch) -> None:
    _, env, _ = _run_setup(demo, monkeypatch, env={"CFLAGS": "-DC", "CXXFLAGS": "-g"})
    assert env["CFLAGS"] == "-O2 -DNDEBUG -DC"
    assert env["CXXFLAGS"] == "-O2 -DNDEBUG -g"
    assert "-Wl,-s" not in env["LDCXXSHARED"]


@pytest.mark.parametrize(
    "suffix, triple, tag",
    [
        (".cpython-311-x86_64-linux-gnu.so", "aarch64-linux-gnu.2.28", "manylinux_2_28_aarch64"),
        (".cpython-311-x86_64-linux-musl.so", "aarch64-linux-musl", "musllinux_1_2_aarch64"),
    ],
)
def test_setup_py_cross_builds(demo, monkeypatch, suffix, triple, tag) -> None:
    captured, env, config = _run_setup(
        demo, monkeypatch, env={"ZYNG_TARGET_ARCH": "aarch64"}, suffix=suffix
    )
    assert env["CC"].endswith("-target " + triple)
    assert captured["options"]["bdist_wheel"] == {"plat_name": tag}
    assert config["EXT_SUFFIX"] == suffix.replace("x86_64", "aarch64")


def test_setup_py_forces_the_unix_compiler_class(demo, monkeypatch) -> None:
    # Windows' distutils defaults to MSVCCompiler, which ignores CC/LDSHARED/AR.
    captured, _, config = _run_setup(demo, monkeypatch, "win32")
    assert captured["options"]["build_ext"] == {"compiler": "unix"}
    # POSIX-only variables are missing on Windows, yet distutils concatenates them.
    assert config["CCSHARED"] == ""


def test_setup_py_defines_ms_win64_on_windows(demo, monkeypatch) -> None:
    # CPython's pyconfig.h only detects 64-bit Windows under MSVC; without the
    # macro Cython's pointer-size check divides by zero with zig.
    captured, _, _ = _run_setup(demo, monkeypatch, "win32")
    assert ("MS_WIN64", None) in captured["ext_modules"][0]["define_macros"]


def test_setup_py_macos_resolves_python_symbols_lazily(demo, monkeypatch) -> None:
    _, env, _ = _run_setup(demo, monkeypatch, "darwin")
    assert "-undefined dynamic_lookup" in env["LDSHARED"]
    assert "-undefined dynamic_lookup" in env["LDCXXSHARED"]


def test_setup_py_keeps_backslashes_out_of_the_zig_path(demo, monkeypatch) -> None:
    _, env, _ = _run_setup(demo, monkeypatch, "win32", env={"ZYNG_ZIG": "C:\\zig\\zig.exe"})
    assert env["CC"].startswith('"C:/zig/zig.exe" cc')


def test_setup_py_ships_stubs_and_what_a_rebuild_needs(demo, monkeypatch) -> None:
    (demo / "include" / "zlib").mkdir()
    (demo / "include" / "zlib" / "zlib.h").write_text("/* header */\n")
    pyproject = demo / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            "c-dependencies = []",
            'c-dependencies = [{ name = "zlib", include = "include/zlib" }]',
        )
    )
    captured, _, _ = _run_setup(demo, monkeypatch)
    assert captured["package_data"] == {"": ["*.pyi", "py.typed"]}
    extension = captured["ext_modules"][0]
    assert extension["sources"] == ["src/demo/_core.pyx"]
    # `depends` is what puts these into the sdist
    assert {"include/zlib/zlib.h", "src/demo/_core.pyx"} <= set(extension["depends"])


def test_gitignore_keeps_hand_written_c(demo) -> None:
    ignored = (demo / ".gitignore").read_text().splitlines()
    assert not any(line.endswith((".c", ".cpp")) for line in ignored)
    assert "build/" in ignored  # where the generated C goes


def test_sample_test_is_valid_python(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    src = (tmp_path / "tests/test_core.py").read_text()
    compile(src, str(tmp_path / "tests/test_core.py"), "exec")
    for name in ("hello", "c_sqrt", "primes", "mean"):
        assert name in src


def test_pyx_has_libc_and_c_sqrt(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    pyx = (tmp_path / "src/demo/_core.pyx").read_text()
    init = (tmp_path / "src/demo/__init__.py").read_text()
    assert "from libc.math cimport sqrt" in pyx
    assert "double[::1]" in pyx
    for name in ("hello", "c_sqrt", "primes", "mean"):
        assert f"def {name}(" in pyx
        assert name in init


def test_stub_matches_pyx_api(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    pyi = (tmp_path / "src/demo/_core.pyi").read_text()
    compile(pyi, str(tmp_path / "src/demo/_core.pyi"), "exec")
    assert "def hello() -> str" in pyi
    for name in ("c_sqrt", "primes", "mean"):
        assert f"def {name}(" in pyi


def test_build_requires_tomli_backport_marker(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    data = tomlkit.parse((tmp_path / "pyproject.toml").read_text())
    requires = data["build-system"]["requires"]
    assert any("tomli" in r and "python_version" in r for r in requires), requires


def test_generated_setup_py_has_tomli_fallback(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    src = (tmp_path / "setup.py").read_text()
    assert "tomllib" in src
    assert "import tomli" in src


def test_package_dir_named_after_slug(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="My Cool-Lib", python="3.10")
    assert (tmp_path / "src/my_cool_lib/_core.pyx").is_file()
    data = tomlkit.parse((tmp_path / "pyproject.toml").read_text())
    assert data["tool"]["zyng"]["package"] == "my_cool_lib"
    assert data["project"]["name"] == "My Cool-Lib"


# --- package_slug edge cases ------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("demo", "demo"),
        ("Demo", "demo"),
        ("My Cool-Lib", "my_cool_lib"),
        ("foo.bar.baz", "foo_bar_baz"),
        ("  spaced  ", "spaced"),
        ("a--b__c", "a_b_c"),
        ("123abc", "_123abc"),
        ("123", "_123"),
        ("!!!", "pkg"),
        ("", "pkg"),
        ("___", "pkg"),
        ("UPPER", "upper"),
        ("with9digits", "with9digits"),
        ("café", "caf"),  # non-ascii stripped
    ],
)
def test_package_slug(name: str, expected: str) -> None:
    assert scaffold.package_slug(name) == expected


def test_package_slug_is_valid_identifier() -> None:
    for name in ["demo", "123", "!!!", "My-Lib", "foo.bar", "9x"]:
        assert scaffold.package_slug(name).isidentifier()
