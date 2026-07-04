"""Unit tests for zang.scaffold (hermetic, no subprocess, no compiler)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from zang import scaffold


# --- file-set rendering -----------------------------------------------------

EXPECTED_FILES = [
    "pyproject.toml",
    "_zang_build.py",
    "setup.py",
    "setup.cfg",
    "MANIFEST.in",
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
    assert not (tmp_path / ".zang").exists(), ".zang/ must never be scaffolded"


def test_pyproject_parses_and_has_tool_zang(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())

    bs = data["build-system"]
    assert bs["build-backend"] == "_zang_build"
    assert "." in bs["backend-path"]
    assert "setuptools>=74.1" in bs["requires"]
    assert "cython>=3.1" in bs["requires"]
    assert "ziglang>=0.13" in bs["requires"]
    assert not any("conan" in r.lower() for r in bs["requires"])

    zang = data["tool"]["zang"]
    assert zang["package"] == "demo"
    assert zang["modules"] == ["_core"]
    assert zang["c-dependencies"] == []
    assert "with_c" not in zang

    assert data["project"]["requires-python"] == ">=3.11"

    dev = data["dependency-groups"]["dev"]
    assert not any(d.startswith("conan") for d in dev), "conan must not be in dev deps"


def test_generated_setup_py_compiles(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    src = (tmp_path / "setup.py").read_text()
    compile(src, str(tmp_path / "setup.py"), "exec")
    assert "package_data" in src
    assert "*.pyi" in src


def test_generated_setup_py_defines_ms_win64_on_windows(tmp_path: Path) -> None:
    # CPython's Windows pyconfig.h only sets MS_WIN64 (and derives
    # SIZEOF_VOID_P from it) inside an #ifdef _MSC_VER block. zig's default
    # windows-gnu target never defines _MSC_VER, so pyconfig.h silently
    # hardcodes SIZEOF_VOID_P=4 even on a genuine 64-bit build, and Cython's
    # generated `1 / (SIZEOF_VOID_P == sizeof(void*))` sanity check divides
    # by zero. Verified directly against CPython 3.11's actual pyconfig.h
    # logic, cross-compiled with zig: reproduces the exact reported error
    # without -DMS_WIN64, and compiles clean with it.
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    src = (tmp_path / "setup.py").read_text()
    assert "MS_WIN64" in src
    assert "extra_compile_args" in src


def test_generated_setup_py_blanks_missing_sysconfig_vars(tmp_path: Path) -> None:
    # Windows' sysconfig leaves POSIX/Makefile-only vars like CCSHARED missing
    # entirely (not merely present-with-None), and distutils'
    # customize_compiler() concatenates them into command strings with no
    # environment-variable override available. setup.py must check via
    # dict.get() (which returns None for a missing key too), not just iterate
    # existing dict items, or the missing-key case silently falls through.
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    src = (tmp_path / "setup.py").read_text()
    assert "sysconfig.get_config_vars()" in src
    assert "CCSHARED" in src
    assert "_config_vars.get(_key) is None" in src


def test_zang_build_shim_normalizes_windows_backslashes(tmp_path: Path) -> None:
    # distutils' set_executables() runs CC/CXX/LDSHARED/AR strings through
    # split_quoted(), which follows Unix shell backslash-escape rules and
    # silently strips every backslash from a raw sys.executable on Windows.
    # Forward slashes survive that parsing and Windows accepts them fine, so
    # the shim must normalize sys.executable before embedding it.
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    src = (tmp_path / "_zang_build.py").read_text()
    assert 'sys.executable.replace("\\\\", "/")' in src
    assert "ARFLAGS" in src
    assert "LDCXXSHARED" in src


def test_setup_cfg_forces_unix_compiler(tmp_path: Path) -> None:
    # Windows' distutils defaults to MSVCCompiler, which ignores CC/CXX/
    # LDSHARED/AR entirely and demands a real MSVC install. Forcing the unix
    # compiler class via setup.cfg is what lets zig_env() reach zig there too.
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    cfg = (tmp_path / "setup.cfg").read_text()
    assert "[build_ext]" in cfg
    assert "compiler = unix" in cfg


def test_manifest_ships_setup_cfg(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    manifest = (tmp_path / "MANIFEST.in").read_text()
    assert "setup.cfg" in manifest


def test_zang_build_shim_is_valid_python(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    src = (tmp_path / "_zang_build.py").read_text()
    compile(src, str(tmp_path / "_zang_build.py"), "exec")


def test_sample_test_is_valid_python(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    src = (tmp_path / "tests/test_core.py").read_text()
    compile(src, str(tmp_path / "tests/test_core.py"), "exec")
    assert "hello" in src
    assert "c_sqrt" in src


def test_pyx_has_libc_and_c_sqrt(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    pyx = (tmp_path / "src/demo/_core.pyx").read_text()
    init = (tmp_path / "src/demo/__init__.py").read_text()
    assert "from libc.math cimport sqrt" in pyx
    assert "c_sqrt" in pyx
    assert "c_sqrt" in init


def test_stub_matches_pyx_api(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    pyi = (tmp_path / "src/demo/_core.pyi").read_text()
    compile(pyi, str(tmp_path / "src/demo/_core.pyi"), "exec")
    assert "def hello() -> str" in pyi
    assert "def c_sqrt(" in pyi


def test_build_requires_tomli_backport_marker(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())
    requires = data["build-system"]["requires"]
    assert any("tomli" in r and "python_version" in r for r in requires), requires


def test_generated_setup_py_has_tomli_fallback(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    src = (tmp_path / "setup.py").read_text()
    assert "tomllib" in src
    assert "import tomli" in src


def test_manifest_ships_pyi_and_dep_dirs(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    manifest = (tmp_path / "MANIFEST.in").read_text()
    assert "*.pyi" in manifest
    assert "py.typed" in manifest
    assert "include" in manifest
    assert "lib" in manifest


def test_package_dir_named_after_slug(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="My Cool-Lib", python="3.10")
    assert (tmp_path / "src/my_cool_lib/_core.pyx").is_file()
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())
    assert data["tool"]["zang"]["package"] == "my_cool_lib"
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
