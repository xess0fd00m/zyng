"""Unit tests for zang.autopxd (hermetic — no subprocess, no real autopxd)."""

from __future__ import annotations

from pathlib import Path

import pytest

from zang import autopxd, scaffold
from zang.project import Project


def _make_project(tmp_path: Path) -> Project:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    return Project.load(tmp_path)


# ---------------------------------------------------------------------------
# _lib_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref,expected",
    [
        ("zlib/1.3.1", "zlib"),
        ("openssl/3.2.0", "openssl"),
        ("boost/1.84.0@user/stable", "boost"),
    ],
)
def test_lib_name_extracts_name(ref: str, expected: str) -> None:
    assert autopxd._lib_name(ref) == expected


# ---------------------------------------------------------------------------
# _find_header
# ---------------------------------------------------------------------------


def test_find_header_by_name(tmp_path: Path) -> None:
    inc = tmp_path / "include"
    inc.mkdir()
    (inc / "zlib.h").write_text("/* zlib */")
    (inc / "zconf.h").write_text("/* zconf */")

    result = autopxd._find_header("zlib", [str(inc)])
    assert result == inc / "zlib.h"


def test_find_header_single_fallback(tmp_path: Path) -> None:
    inc = tmp_path / "include"
    inc.mkdir()
    only = inc / "mylib.h"
    only.write_text("/* mylib */")

    result = autopxd._find_header("something_else", [str(inc)])
    assert result == only


def test_find_header_ambiguous_returns_none(tmp_path: Path) -> None:
    inc = tmp_path / "include"
    inc.mkdir()
    (inc / "a.h").write_text("")
    (inc / "b.h").write_text("")

    result = autopxd._find_header("zlib", [str(inc)])
    assert result is None


def test_find_header_missing_returns_none(tmp_path: Path) -> None:
    inc = tmp_path / "include"
    inc.mkdir()
    assert autopxd._find_header("zlib", [str(inc)]) is None


def test_find_header_project_in_subdir(tmp_path: Path) -> None:
    inc = tmp_path / "include"
    subdir = inc / "libdbf"
    subdir.mkdir(parents=True)
    header = subdir / "libdbf.h"
    header.write_text("/* libdbf */")

    result = autopxd._find_header("libdbf", [str(inc)])
    assert result == header


def test_find_header_case_mismatched_subdir(tmp_path: Path) -> None:
    """cJSON installs to include/cjson/cJSON.h — subdir casing differs from the
    dep name, so neither the top-level nor same-case subdir checks match."""
    inc = tmp_path / "include"
    subdir = inc / "cjson"
    subdir.mkdir(parents=True)
    header = subdir / "cJSON.h"
    header.write_text("/* cJSON */")

    result = autopxd._find_header("cJSON", [str(inc)])
    assert result == header


# ---------------------------------------------------------------------------
# generate — mocked subprocess
# ---------------------------------------------------------------------------


def test_generate_writes_pxd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _make_project(tmp_path)
    inc = tmp_path / "include"
    inc.mkdir()
    (inc / "zlib.h").write_text("/* zlib */")

    pxd_content = "cdef extern from 'zlib.h':\n    pass\n"

    import subprocess

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=pxd_content, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    out = autopxd.generate(project, "zlib", [str(inc)])
    assert out == project.src_dir / "zlib.pxd"
    assert out.read_text() == pxd_content


def test_generate_returns_none_when_header_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    out = autopxd.generate(project, "zlib", [str(tmp_path / "include")])
    assert out is None


def test_generate_raises_autopxd_error_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    inc = tmp_path / "include"
    inc.mkdir()
    (inc / "zlib.h").write_text("")

    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout="", stderr="libclang not available"),
    )

    with pytest.raises(autopxd.AutopxdError) as exc_info:
        autopxd.generate(project, "zlib", [str(inc)])
    assert exc_info.value.header.name == "zlib.h"
    assert "libclang" in exc_info.value.stderr


def test_generate_passes_include_dirs_to_autopxd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    inc = tmp_path / "include"
    inc.mkdir()
    (inc / "zlib.h").write_text("/* zlib */")

    import subprocess

    captured: list = []

    def fake_run(argv, **kwargs):
        captured.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="cdef extern from 'zlib.h': pass\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    autopxd.generate(project, "zlib", [str(inc)])

    assert captured, "subprocess.run not called"
    argv = captured[0]
    assert "-I" in argv
    assert str(inc) in argv
