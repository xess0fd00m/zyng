"""Builds with real libraries: slow, needs the network. Run with ``pytest -m integration``."""

from __future__ import annotations

import platform
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_CJSON_PYX = """\
cdef extern from "cjson/cJSON.h":
    const char* cJSON_Version()


def version():
    return cJSON_Version()
"""


def zyng(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "zyng.cli", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )


def ok(result: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
    return result


def new_project(tmp_path: Path, pyx: str) -> Path:
    ok(zyng("init", "demo", "--no-git", "--no-sync", "--python", "3.12", cwd=tmp_path))
    project = tmp_path / "demo"
    (project / "src/demo/_core.pyx").write_text(pyx, encoding="utf-8")
    (project / "src/demo/__init__.py").write_text("", encoding="utf-8")
    (project / "src/demo/_core.pyi").unlink(missing_ok=True)
    return project


def check_wheel(project: Path, code: str) -> None:
    ok(zyng("build", "--no-sdist", "--python", "3.12", cwd=project))
    wheels = list((project / "dist").glob("*.whl"))
    assert len(wheels) == 1, f"expected 1 wheel, got {wheels}"
    ok(
        subprocess.run(
            [
                "uv",
                "run",
                "--no-project",
                "--managed-python",
                "--python",
                "3.12",
                "--with",
                str(wheels[0]),
                "python",
                "-c",
                code,
            ],
            cwd=project.parent,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
    )


def test_numpy(tmp_path: Path) -> None:
    pyx = """\
cimport numpy as cnp

cnp.import_array()


def total(cnp.ndarray[cnp.float64_t, ndim=1] a):
    cdef Py_ssize_t i
    cdef double s = 0.0
    for i in range(a.shape[0]):
        s += a[i]
    return s
"""
    project = new_project(tmp_path, pyx)
    ok(zyng("add", "numpy", cwd=project))
    check_wheel(
        project,
        "import numpy as np, demo._core as c; assert c.total(np.ones(3)) == 3",
    )


def test_cpp_exceptions_and_extra_source(tmp_path: Path) -> None:
    pyx = """\
# distutils: language = c++
# distutils: sources = src/demo/extra.cc

from libcpp.vector cimport vector

cdef extern from *:
    \"\"\"
    #include <stdexcept>
    #ifndef __OPTIMIZE__
    #error "C++ modules must be compiled with optimisation"
    #endif
    int add(int a, int b);
    static int boom() { throw std::runtime_error("boom"); }
    \"\"\"
    int add(int a, int b)
    int boom() except +


def total(vector[int] xs):
    cdef int s = 0
    cdef int x
    for x in xs:
        s = add(s, x)
    return s


def fail():
    return boom()
"""
    project = new_project(tmp_path, pyx)
    (project / "src/demo/extra.cc").write_text(
        "int add(int a, int b) { return a + b; }\n",
        encoding="utf-8",
    )
    check_wheel(
        project,
        (
            "import demo._core as c; "
            "assert c.total([1, 2, 3]) == 6\n"
            "try:\n"
            "    c.fail()\n"
            "except RuntimeError as exc:\n"
            "    assert str(exc) == 'boom'\n"
            "else:\n"
            "    raise AssertionError('expected RuntimeError')"
        ),
    )


def test_conan_c_library(tmp_path: Path) -> None:
    project = new_project(tmp_path, _CJSON_PYX)
    ok(zyng("add-c", "cjson/1.7.18", cwd=project))
    check_wheel(project, 'import demo._core as c; assert c.version() == b"1.7.18"')


def test_conan_cpp_library(tmp_path: Path) -> None:
    pyx = """\
# distutils: language = c++

from libcpp.string cimport string

cdef extern from *:
    \"\"\"
    #include <string>
    #include <fmt/core.h>
    static std::string f(int x) { return fmt::format("v={}", x); }
    \"\"\"
    string f(int x)


def go(int x):
    return f(x)
"""
    project = new_project(tmp_path, pyx)
    ok(zyng("add-c", "fmt/10.2.1", cwd=project))
    check_wheel(project, 'import demo._core as c; assert c.go(4) == b"v=4"')


@pytest.mark.skipif(sys.platform == "win32", reason="its libjpeg needs Autotools")
def test_conan_library_with_many_dependencies(tmp_path: Path) -> None:
    # Autotools and CMake builds, and libraries that several others share.
    pyx = """\
cdef extern from "tiffio.h":
    const char* TIFFGetVersion()
    int TIFFIsCODECConfigured(unsigned short codec)


def check():
    assert b"4.6.0" in TIFFGetVersion()
    for codec in (5, 7, 8, 34925):  # lzw, jpeg, deflate, lzma
        assert TIFFIsCODECConfigured(codec), codec
"""
    project = new_project(tmp_path, pyx)
    ok(zyng("add-c", "libtiff/4.6.0", cwd=project))
    check_wheel(project, "import demo._core as c; c.check()")


def test_git_library(tmp_path: Path) -> None:
    project = new_project(tmp_path, _CJSON_PYX)
    ok(
        zyng(
            "add-c",
            "--git",
            "https://github.com/DaveGamble/cJSON",
            "--rev",
            "v1.7.18",
            "--name",
            "cjson",
            "--cmake-option",
            "ENABLE_CJSON_TEST=OFF",
            cwd=project,
        )
    )
    check_wheel(project, 'import demo._core as c; assert c.version() == b"1.7.18"')


@pytest.mark.skipif(
    not (sys.platform == "linux" and platform.machine() == "x86_64"),
    reason="requires linux x86_64",
)
def test_cross_build_refuses_a_library_for_another_architecture(tmp_path: Path) -> None:
    project = new_project(tmp_path, _CJSON_PYX)
    ok(zyng("add-c", "cjson/1.7.18", cwd=project))
    res = zyng("build", "--target", "aarch64-linux-gnu", cwd=project)
    assert res.returncode != 0
    assert list((project / "dist").glob("*.whl")) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="reads a Mach-O file")
def test_macos_wheel_runs_on_the_version_its_tag_names(tmp_path: Path) -> None:
    project = new_project(tmp_path, "def one():\n    return 1\n")
    check_wheel(project, "import demo._core as c; assert c.one() == 1")
    wheel = next((project / "dist").glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        member = next(n for n in archive.namelist() if n.endswith(".so"))
        extension = archive.extract(member, tmp_path)
    load_commands = subprocess.check_output(["otool", "-l", extension], text=True)
    minimum = re.search(r"minos (\d+)\.(\d+)", load_commands)
    tagged = re.search(r"macosx_(\d+)_(\d+)", wheel.name)
    assert tuple(map(int, minimum.groups())) <= tuple(map(int, tagged.groups()))
