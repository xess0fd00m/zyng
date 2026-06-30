"""Unit tests for zang.scaffold (hermetic, no subprocess, no compiler)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from zang import scaffold


# --- file-set rendering -----------------------------------------------------

COMMON_FILES = [
    "pyproject.toml",
    "_zang_build.py",
    "setup.py",
    ".gitignore",
    "README.md",
    "src/demo/__init__.py",
    "src/demo/_core.pyx",
]


@pytest.mark.parametrize("with_c", [False, True])
def test_render_project_file_set(tmp_path: Path, with_c: bool) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=with_c, python="3.10")

    for rel in COMMON_FILES:
        assert (tmp_path / rel).is_file(), f"missing {rel}"

    conanfile = tmp_path / "conanfile.txt"
    if with_c:
        assert conanfile.is_file(), "conanfile.txt must exist when with_c=True"
    else:
        assert not conanfile.exists(), "conanfile.txt must NOT exist when with_c=False"


@pytest.mark.parametrize("with_c", [False, True])
def test_pyproject_parses_and_has_tool_zang(tmp_path: Path, with_c: bool) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=with_c, python="3.11")
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())

    # build-system contract
    bs = data["build-system"]
    assert bs["build-backend"] == "_zang_build"
    assert "." in bs["backend-path"]
    assert "setuptools>=74.1" in bs["requires"]
    assert "cython>=3.1" in bs["requires"]
    assert "ziglang>=0.13" in bs["requires"]

    # [tool.zang] contract
    zang = data["tool"]["zang"]
    assert zang["package"] == "demo"
    assert zang["modules"] == ["_core"]
    assert zang["with_c"] is with_c

    # requires-python reflects the python arg
    assert data["project"]["requires-python"] == ">=3.11"

    # dependency-groups present; conan only when with_c
    dev = data["dependency-groups"]["dev"]
    has_conan = any(d.startswith("conan") for d in dev)
    assert has_conan is with_c


@pytest.mark.parametrize("with_c", [False, True])
def test_generated_setup_py_compiles(tmp_path: Path, with_c: bool) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=with_c, python="3.10")
    src = (tmp_path / "setup.py").read_text()
    # Just checks it is syntactically valid Python; does not execute it.
    compile(src, str(tmp_path / "setup.py"), "exec")


def test_with_c_pyx_uses_libm_and_init_reexports(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=True, python="3.10")
    pyx = (tmp_path / "src/demo/_core.pyx").read_text()
    init = (tmp_path / "src/demo/__init__.py").read_text()
    assert "from libc.math cimport sqrt" in pyx
    assert "c_sqrt" in pyx
    assert "c_sqrt" in init


def test_without_c_pyx_has_no_libm(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=False, python="3.10")
    pyx = (tmp_path / "src/demo/_core.pyx").read_text()
    assert "libc.math" not in pyx
    assert "c_sqrt" not in pyx


def test_zang_build_shim_is_valid_python(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=False, python="3.11")
    src = (tmp_path / "_zang_build.py").read_text()
    compile(src, str(tmp_path / "_zang_build.py"), "exec")


def test_pyproject_uses_zang_build_backend(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=False, python="3.11")
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())
    bs = data["build-system"]
    assert bs["build-backend"] == "_zang_build"
    assert "." in bs["backend-path"]


def test_build_requires_tomli_backport_marker(tmp_path: Path) -> None:
    # P1 fix: setup.py uses tomllib; for Python 3.10 a tomli backport is needed,
    # declared in build-system.requires with an env marker.
    scaffold.render_project(tmp_path, name="demo", with_c=False, python="3.10")
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())
    requires = data["build-system"]["requires"]
    assert any("tomli" in r and "python_version" in r for r in requires), requires


def test_generated_setup_py_has_tomli_fallback(tmp_path: Path) -> None:
    # P1 fix: setup.py falls back to `import tomli as tomllib` on Python 3.10.
    scaffold.render_project(tmp_path, name="demo", with_c=False, python="3.10")
    src = (tmp_path / "setup.py").read_text()
    assert "tomllib" in src
    assert "import tomli" in src


def test_conanfile_has_requires_section(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="demo", with_c=True, python="3.10")
    text = (tmp_path / "conanfile.txt").read_text()
    assert "[requires]" in text
    assert "[generators]" in text


def test_package_dir_named_after_slug(tmp_path: Path) -> None:
    scaffold.render_project(tmp_path, name="My Cool-Lib", with_c=False, python="3.10")
    # slug is my_cool_lib
    assert (tmp_path / "src/my_cool_lib/_core.pyx").is_file()
    data = tomllib.loads((tmp_path / "pyproject.toml").read_text())
    assert data["tool"]["zang"]["package"] == "my_cool_lib"
    # distribution name keeps the original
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
