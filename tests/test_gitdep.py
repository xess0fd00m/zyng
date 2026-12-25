"""Unit tests for zyng.gitdep (clone(), fetch_and_build(), wrapper scripts).

Hermetic: monkeypatches ``gitdep.subprocess.run`` to record argv instead of
spawning real ``git``/``cmake`` processes, and fakes the filesystem state a
real clone/build would produce (a ``clone_dir`` with an ``include/``/``lib/``
for ``plain``, an ``install_dir`` with the same for ``cmake``).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

from zyng import builder, gitdep
from zyng.project import Project

_REAL_ZIG_PATH = gitdep._zig_path


@pytest.fixture(autouse=True)
def fake_zig_path(monkeypatch):
    """Locating zig runs the project's python, which these tests fake."""
    monkeypatch.setattr(gitdep, "_zig_path", lambda project: "/fake/zig")


@pytest.fixture
def fake_subprocess_run(monkeypatch):
    """Patch subprocess.run inside zyng.gitdep; returns recorded argv lists."""
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True, **kwargs):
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
    def fake_run(argv, cwd=None, check=True, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="'git' not found on PATH"):
        gitdep.clone("https://example.com/mylib", None, tmp_path / "src")


def test_clone_raises_on_failure(monkeypatch, tmp_path: Path) -> None:
    def fake_run(argv, cwd=None, check=True, **kwargs):
        raise subprocess.CalledProcessError(128, argv)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="failed"):
        gitdep.clone("https://example.com/bogus", None, tmp_path / "src")


def test_fetch_and_build_plain_finds_include_and_lib(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True, **kwargs):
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

    def fake_run(argv, cwd=None, check=True, **kwargs):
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

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "CMakeLists.txt").write_text("")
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


@pytest.mark.skipif(os.name == "nt", reason="inspects POSIX shell wrappers")
def test_fetch_and_build_cmake_wrapper_scripts_use_vendored_uv_run(
    monkeypatch, tmp_path: Path
) -> None:
    # A vendor-zig project's "python" only resolves inside `uv run` -- the
    # generated wrapper script must account for that rather than emitting a
    # bare "python" that would resolve to whatever's on PATH.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "python")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "CMakeLists.txt").write_text("")
        elif argv[0] == "cmake" and argv[1] == "--install":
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
    assert "export ZYNG_ZIG=/fake/zig" in content
    # Never the bare host: that would leak its CPU and glibc into the wheel.
    assert f"export ZYNG_TARGET={shlex.quote(project.zig_target() or '')}" in content
    assert f"{sys.executable} -m zyng.zigcc cc" in content
    # ar doesn't go through the shim: it runs the vendored ziglang directly.
    ar = (tmp_path / "clone-zig-wrappers" / "zigar").read_text()
    assert "uv run --project" in ar
    assert "--no-sync python -m ziglang ar" in ar
    assert "TARGET" not in ar


def test_build_cmake_rejects_missing_cmakelists(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            Path(argv[3]).mkdir(parents=True)  # no CMakeLists.txt written
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="no CMakeLists.txt found"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "cmake", tmp_path / "clone", tmp_path / "install"
        )


def test_build_configure_runs_directly_when_configure_already_present(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure").write_text("#!/bin/sh\n")
        elif argv[:2] == ["make", "install"]:
            install_dir = tmp_path / "install"
            (install_dir / "include").mkdir(parents=True)
            (install_dir / "lib").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
    )

    # no autoreconf -- configure already existed
    assert not any(argv[0] == "autoreconf" for argv in calls)
    configure_call = next(argv for argv in calls if argv[0] == str(tmp_path / "clone" / "configure"))
    assert f"--prefix={tmp_path / 'install'}" in configure_call
    assert "--enable-static" in configure_call
    assert "--disable-shared" in configure_call
    assert any(a.startswith("CC=") for a in configure_call)
    assert any(a.startswith("CXX=") for a in configure_call)
    assert any(a.startswith("AR=") for a in configure_call)
    assert any(a.startswith("RANLIB=") for a in configure_call)
    assert any(argv[:2] == ["make", "install"] for argv in calls)
    assert any(argv == ["make"] for argv in calls)

    assert result.include == tmp_path / "install" / "include"
    assert result.lib == tmp_path / "install" / "lib"


def test_build_configure_bootstraps_via_autoreconf_when_missing(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure.ac").write_text("")
        elif argv == [str(tmp_path / "clone" / "autoreconf")]:
            pass
        elif argv[:1] == ["autoreconf"]:
            # simulate autoreconf generating the configure script
            (tmp_path / "clone" / "configure").write_text("#!/bin/sh\n")
        elif argv[:2] == ["make", "install"]:
            (tmp_path / "install" / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    gitdep.fetch_and_build(
        project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
    )

    assert calls[1] == ["autoreconf", "-fi"]


def test_build_configure_autoreconf_failure_suggests_manual_build(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure.ac").write_text("")
        elif argv[:1] == ["autoreconf"]:
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="add-c --include DIR --lib DIR"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
        )


def test_build_configure_make_failure_suggests_manual_build(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure").write_text("#!/bin/sh\n")
        elif argv[:1] == ["make"] and len(argv) == 1:
            raise subprocess.CalledProcessError(2, argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="add-c --include DIR --lib DIR"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
        )


def test_build_configure_raises_clear_error_when_not_autotools(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            Path(argv[3]).mkdir(parents=True)  # no configure / configure.ac / configure.in
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="doesn't look like an Autotools project"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
        )


def test_fetch_and_build_rejects_configure_on_windows(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="MSYS2 or WSL"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "configure", tmp_path / "clone", tmp_path / "install"
        )


def test_fetch_and_build_rejects_autodetected_configure_on_windows(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure.ac").write_text("")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="MSYS2 or WSL"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, None, tmp_path / "clone", tmp_path / "install"
        )


def test_fetch_and_build_cmake_allowed_on_windows_uses_bat_wrapper_and_ninja(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "C:/fake/python.exe")
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "CMakeLists.txt").write_text("")
        elif argv[0] == "cmake" and argv[1] == "--install":
            install_dir = tmp_path / "install"
            (install_dir / "include").mkdir(parents=True)
            (install_dir / "lib").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project, "https://example.com/mylib", None, "cmake", tmp_path / "clone", tmp_path / "install"
    )
    assert result.include == tmp_path / "install" / "include"

    wrapper = tmp_path / "clone-zig-wrappers" / "zigcc.bat"
    assert wrapper.is_file()
    content = wrapper.read_text()
    assert content.startswith("@echo off")
    assert 'set "ZYNG_ZIG=/fake/zig"\r\n' in wrapper.read_bytes().decode()
    assert "-m zyng.zigcc cc %*" in content
    assert "%*" in content

    configure_call = calls[1]
    assert configure_call[0] == "cmake"
    assert any(a.endswith("zigcc.bat") for a in configure_call if a.startswith("-DCMAKE_C_COMPILER="))
    assert "-G" in configure_call and "Ninja" in configure_call


def test_fetch_and_build_rejects_unknown_build_recipe(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="unknown --build recipe"):
        gitdep.fetch_and_build(
            project, "https://example.com/mylib", None, "bogus", tmp_path / "clone", tmp_path / "install"
        )


def test_fetch_and_build_auto_detects_cmake(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "CMakeLists.txt").write_text("")
        elif argv[0] == "cmake" and argv[1] == "--install":
            install_dir = tmp_path / "install"
            (install_dir / "include").mkdir(parents=True)
            (install_dir / "lib").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project, "https://example.com/mylib", None, None, tmp_path / "clone", tmp_path / "install"
    )
    assert result.build_recipe == "cmake"
    assert result.include == tmp_path / "install" / "include"


def test_fetch_and_build_auto_detects_configure(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure").write_text("#!/bin/sh\n")
        elif argv[:2] == ["make", "install"]:
            install_dir = tmp_path / "install"
            (install_dir / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project, "https://example.com/mylib", None, None, tmp_path / "clone", tmp_path / "install"
    )
    assert result.build_recipe == "configure"


def test_fetch_and_build_auto_detects_plain(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            (clone_dir / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    result = gitdep.fetch_and_build(
        project, "https://example.com/headeronly", None, None, tmp_path / "clone", tmp_path / "install"
    )
    assert result.build_recipe == "plain"
    assert result.include == tmp_path / "clone" / "include"


# --- --target (cross-compiling a git dependency) -----------------------------


def test_target_baked_into_wrapper_script(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "CMakeLists.txt").write_text("")
        elif argv[0] == "cmake" and argv[1] == "--install":
            (tmp_path / "install" / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    gitdep.fetch_and_build(
        project,
        "https://example.com/mylib",
        None,
        "cmake",
        tmp_path / "clone",
        tmp_path / "install",
        target="x86_64-windows-gnu",
    )

    wrapper = tmp_path / "clone-zig-wrappers" / "zigcc"
    assert "export ZYNG_TARGET=x86_64-windows-gnu\n" in wrapper.read_text()
    assert "x86_64-windows-gnu" not in (wrapper.parent / "zigar").read_text()


def test_target_sets_cmake_system_name_and_processor(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "CMakeLists.txt").write_text("")
        elif argv[0] == "cmake" and argv[1] == "--install":
            (tmp_path / "install" / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    gitdep.fetch_and_build(
        project,
        "https://example.com/mylib",
        None,
        "cmake",
        tmp_path / "clone",
        tmp_path / "install",
        target="aarch64-windows-gnu",
    )

    configure_call = calls[1]
    assert "-DCMAKE_SYSTEM_NAME=Windows" in configure_call
    assert "-DCMAKE_SYSTEM_PROCESSOR=aarch64" in configure_call


def test_target_sets_configure_host_triple(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")
    calls: List[List[str]] = []

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure").write_text("#!/bin/sh\n")
        elif argv[:2] == ["make", "install"]:
            (tmp_path / "install" / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    gitdep.fetch_and_build(
        project,
        "https://example.com/mylib",
        None,
        "configure",
        tmp_path / "clone",
        tmp_path / "install",
        target="x86_64-windows-gnu",
    )

    configure_call = next(argv for argv in calls if argv[0] == str(tmp_path / "clone" / "configure"))
    assert "--host=x86_64-w64-mingw32" in configure_call


def test_target_unmapped_triple_for_configure_errors(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/fake/python")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            clone_dir = Path(argv[3])
            clone_dir.mkdir(parents=True)
            (clone_dir / "configure").write_text("#!/bin/sh\n")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="don't know the GNU Autotools --host triple"):
        gitdep.fetch_and_build(
            project,
            "https://example.com/mylib",
            None,
            "configure",
            tmp_path / "clone",
            tmp_path / "install",
            target="riscv64-linux-gnu",
        )


def test_target_rejected_with_plain_recipe(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def fake_run(argv, cwd=None, check=True, **kwargs):
        argv = [str(a) for a in argv]
        if argv[:2] == ["git", "clone"]:
            (Path(argv[3]) / "include").mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    project = _project(tmp_path)
    with pytest.raises(RuntimeError, match="--target has no effect with --build plain"):
        gitdep.fetch_and_build(
            project,
            "https://example.com/headeronly",
            None,
            "plain",
            tmp_path / "clone",
            tmp_path / "install",
            target="x86_64-windows-gnu",
        )


@pytest.mark.parametrize("vendor_zig", [False, True])
def test_zig_path_asks_the_projects_python(monkeypatch, tmp_path: Path, vendor_zig: bool) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "python")
    calls: List[List[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="/site/ziglang\n")

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    assert _REAL_ZIG_PATH(_project(tmp_path, vendor_zig=vendor_zig)) == str(Path("/site/ziglang/zig"))
    assert calls[0][:2] == (["uv", "run"] if vendor_zig else ["python", "-c"])


def test_zig_path_failure_is_a_clear_error(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "python")

    def fake_run(argv, **kwargs):
        raise subprocess.CalledProcessError(1, argv, stderr="No module named 'ziglang'")

    monkeypatch.setattr(gitdep.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="No module named 'ziglang'"):
        _REAL_ZIG_PATH(_project(tmp_path))


def test_cmake_step_accepts_projects_older_than_cmake_4_allows(tmp_path: Path, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(gitdep, "write_zig_wrappers", lambda p, d, tools, target=None: {k: d / k for k in tools})
    monkeypatch.setattr(gitdep, "_run", lambda argv, cwd=None: calls.append(list(argv)))
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / "CMakeLists.txt").touch()
    gitdep._build_cmake(_project(tmp_path), clone, tmp_path / "install", options=["TESTS=OFF"])
    assert "-DCMAKE_POLICY_VERSION_MINIMUM=3.5" in calls[0]
    assert "-DTESTS=OFF" in calls[0]
