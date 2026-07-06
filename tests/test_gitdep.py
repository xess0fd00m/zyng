"""Unit tests for zang.gitdep (clone(), fetch_and_build(), wrapper scripts).

Hermetic: monkeypatches ``gitdep.subprocess.run`` to record argv instead of
spawning real ``git``/``cmake`` processes, and fakes the filesystem state a
real clone/build would produce (a ``clone_dir`` with an ``include/``/``lib/``
for ``plain``, an ``install_dir`` with the same for ``cmake``).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

from zang import builder, gitdep
from zang.project import Project


@pytest.fixture
def fake_subprocess_run(monkeypatch):
    """Patch subprocess.run inside zang.gitdep; returns recorded argv lists."""
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True):
        calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)
    return calls


def _project(tmp_path: Path, vendor_zig: bool = False) -> Project:
    return Project(root=tmp_path, package="demo", modules=["_core"], vendor_zig=vendor_zig)


def test_clone_without_rev(fake_subprocess_run, tmp_path: Path) -> None:
    dest = tmp_path / "src"
    gitdep.clone("https://example.com/mylib", None, dest)
    assert fake_subprocess_run == [["git", "clone", "https://example.com/mylib", str(dest)]]


def test_clone_with_rev_checks_out(fake_subprocess_run, tmp_path: Path) -> None:
    dest = tmp_path / "src"
    gitdep.clone("https://example.com/mylib", "v1.2.3", dest)
    assert fake_subprocess_run == [
        ["git", "clone", "https://example.com/mylib", str(dest)],
        ["git", "checkout", "v1.2.3"],
    ]


def test_clone_raises_clear_error_when_git_missing(monkeypatch, tmp_path: Path) -> None:
    def fake_run(argv, cwd=None, check=True):
        raise FileNotFoundError()

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="'git' not found on PATH"):
        gitdep.clone("https://example.com/mylib", None, tmp_path / "src")


def test_clone_raises_on_failure(monkeypatch, tmp_path: Path) -> None:
    def fake_run(argv, cwd=None, check=True):
        raise subprocess.CalledProcessError(128, argv)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="failed"):
        gitdep.clone("https://example.com/bogus", None, tmp_path / "src")


def test_fetch_and_build_plain_finds_include_and_lib(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            (clone_dir / "include").mkdir(parents=True)
            (clone_dir / "lib").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project,
        "https://example.com/headeronly",
        None,
        "plain",
        tmp_path / "clone",
        tmp_path / "install",
    )
    assert result.include == tmp_path / "clone" / "include"
    assert result.lib == tmp_path / "clone" / "lib"


def test_fetch_and_build_plain_header_only_has_no_lib(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            (clone_dir / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project, "https://example.com/headeronly", None, "plain", tmp_path / "clone", tmp_path / "install"
    )
    assert result.include is not None
    assert result.lib is None


def test_fetch_and_build_cmake_invokes_configure_build_install(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            pass  # clone_dir itself is created by TemporaryDirectory's parent in real use
        elif argv[0] == "cmake" and argv[1] == "--install":
            install_dir = tmp_path / "install"
            (install_dir / "include").mkdir(parents=True)
            (install_dir / "lib").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project,
        "https://example.com/mylib",
        "v1.0",
        "cmake",
        tmp_path / "clone",
        tmp_path / "install",
    )

    assert calls[0] == ["git", "clone", "https://example.com/mylib", str(tmp_path / "clone")]
    assert calls[1] == ["git", "checkout", "v1.0"]
    configure = calls[2]
    assert configure[0] == "cmake"
    assert "-S" in configure and str(tmp_path / "clone") in configure
    assert any(a.startswith("-DCMAKE_C_COMPILER=") for a in configure)
    assert any(a.startswith("-DCMAKE_CXX_COMPILER=") for a in configure)
    assert any(a.startswith("-DCMAKE_AR=") for a in configure)
    assert any(a == f"-DCMAKE_INSTALL_PREFIX={tmp_path / 'install'}" for a in configure)
    assert calls[3][:2] == ["cmake", "--build"]
    assert calls[4][:2] == ["cmake", "--install"]

    assert result.include == tmp_path / "install" / "include"
    assert result.lib == tmp_path / "install" / "lib"


def test_fetch_and_build_cmake_wrapper_scripts_use_vendored_uv_run(
    monkeypatch, tmp_path: Path
) -> None:
    # A vendor-zig project's "python" only resolves inside `uv run` -- the
    # generated wrapper script must account for that rather than emitting a
    # bare "python" that would resolve to whatever's on PATH.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "python")

    def fake_run(argv, cwd=None, check=True):
        argv = [str(a) for a in argv]
        if argv[0] == "cmake" and argv[1] == "--install":
            install_dir = tmp_path / "install"
            (install_dir / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path, vendor_zig=True)
    gitdep.fetch_and_build(
        project, "https://example.com/mylib", None, "cmake", tmp_path / "clone", tmp_path / "install"
    )

    wrapper = tmp_path / "clone-zig-wrappers" / "zigcc"
    assert wrapper.is_file()
    content = wrapper.read_text()
    assert "uv run --project" in content
    assert "--no-sync python -m ziglang cc" in content


def test_fetch_and_build_rejects_windows(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="Windows"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "cmake", tmp_path / "clone", tmp_path / "install"
        )


def test_fetch_and_build_rejects_unknown_build_recipe(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="unknown --build recipe"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
        )
