"""Unit tests for zang.stubgen (default_header(), generate()).

Most tests here mock ``stubgen.subprocess.run`` to avoid depending on
whether ``autopxd2`` happens to be installed; one test
(``test_generate_against_real_autopxd2``) is skipped unless the real
``autopxd`` executable is on PATH, and exercises it for real against a small
fixture header when it is -- this is the "assert on generated .pxd content,
not just 'it ran without crashing'" case the tracking issue asked for.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import List

import pytest

from zang import stubgen


@pytest.fixture(autouse=True)
def _pin_autopxd_executable(monkeypatch):
    """Pin AUTOPXD to the bare name for deterministic argv assertions.

    zang.stubgen.AUTOPXD is resolved once at import time against
    sys.executable's directory (see zang.toolexe.resolve) -- which, under
    'uv run pytest', finds a real sibling 'autopxd' script (autopxd2 is now
    a project dependency of zang itself) and resolves to an absolute path.
    Tests here only care about argv *shape*, not that resolution; toolexe's
    own tests cover the resolution logic itself.
    """
    monkeypatch.setattr(stubgen, "AUTOPXD", "autopxd")


def test_default_header_prefers_name_dot_h(tmp_path: Path) -> None:
    (tmp_path / "zlib.h").write_text("")
    (tmp_path / "zconf.h").write_text("")
    assert stubgen.default_header(tmp_path, "zlib") == tmp_path / "zlib.h"


def test_default_header_falls_back_to_sole_header(tmp_path: Path) -> None:
    (tmp_path / "mylib.h").write_text("")
    assert stubgen.default_header(tmp_path, "somethingelse") == tmp_path / "mylib.h"


def test_default_header_raises_when_no_headers(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="no .h files"):
        stubgen.default_header(tmp_path, "mylib")


def test_default_header_raises_when_ambiguous(tmp_path: Path) -> None:
    (tmp_path / "a.h").write_text("")
    (tmp_path / "b.h").write_text("")
    with pytest.raises(RuntimeError, match="multiple headers"):
        stubgen.default_header(tmp_path, "mylib")


@pytest.fixture
def fake_subprocess_run(monkeypatch):
    calls: List[List[str]] = []

    def fake_run(argv, check=True):
        calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(stubgen.subprocess, "run", fake_run)
    return calls


def test_generate_invokes_autopxd_with_default_header(fake_subprocess_run, tmp_path: Path) -> None:
    (tmp_path / "zlib.h").write_text("")
    output = stubgen.generate(tmp_path, "zlib")
    assert output == tmp_path / "zlib.pxd"
    assert fake_subprocess_run == [
        ["autopxd", "-I", str(tmp_path), str(tmp_path / "zlib.h"), str(tmp_path / "zlib.pxd")]
    ]


def test_generate_accepts_explicit_header(fake_subprocess_run, tmp_path: Path) -> None:
    (tmp_path / "other.h").write_text("")
    output = stubgen.generate(tmp_path, "zlib", tmp_path / "other.h")
    assert output == tmp_path / "zlib.pxd"
    assert fake_subprocess_run[0][3] == str(tmp_path / "other.h")


def test_generate_raises_clear_error_when_autopxd_missing(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "zlib.h").write_text("")

    def fake_run(argv, check=True):
        raise FileNotFoundError()

    monkeypatch.setattr(stubgen.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="could not run autopxd2"):
        stubgen.generate(tmp_path, "zlib")


def test_generate_raises_on_autopxd_failure(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "zlib.h").write_text("")

    def fake_run(argv, check=True):
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(stubgen.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="failed"):
        stubgen.generate(tmp_path, "zlib")


@pytest.mark.skipif(shutil.which("autopxd") is None, reason="autopxd2 not installed")
def test_generate_against_real_autopxd2(tmp_path: Path) -> None:
    (tmp_path / "mylib.h").write_text(
        "typedef struct { int a; int b; } point_t;\n"
        "int mylib_add(int a, int b);\n"
        "point_t mylib_make_point(int a, int b);\n"
    )

    output = stubgen.generate(tmp_path, "mylib")

    assert output == tmp_path / "mylib.pxd"
    content = output.read_text()
    assert "int mylib_add(int a, int b)" in content
    assert "point_t mylib_make_point(int a, int b)" in content
    assert "point_t" in content and "int a" in content and "int b" in content
