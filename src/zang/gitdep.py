"""Clone + build a C/C++ dependency from git for ``zang add-c --git``.

Builds go through zig -- the same guarantee ``zang build`` gives the Cython
extension itself, no system gcc/clang/MSVC -- by pointing CMake's
``CMAKE_C_COMPILER``/``CMAKE_CXX_COMPILER``/``CMAKE_AR`` at tiny generated
wrapper scripts that ``exec`` the same ``<python> -m ziglang <tool>``
invocation :func:`zang.builder.zig_env` uses, resolved via
:func:`zang.builder.ziglang_python` so shared-vs-vendored ``ziglang`` works
identically to the rest of zang. CMake requires ``CMAKE_<LANG>_COMPILER`` to
be a single executable (no embedded arguments), which is why a wrapper script
is needed at all -- verified empirically: passing ``"<python> -m ziglang cc"``
directly is not accepted.

Linux/macOS only for this first pass -- see :func:`fetch_and_build`.
"""

from __future__ import annotations

import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence

from zang import builder
from zang.project import Project

GIT = "git"
CMAKE = "cmake"

#: ``--build`` recipes ``add-c --git`` understands.
BUILD_RECIPES = ("cmake", "plain")


def _run(argv: Sequence[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Run a git/cmake subprocess -- the single choke point for this module's shell-outs."""
    argv = [str(a) for a in argv]
    try:
        return subprocess.run(argv, cwd=str(cwd) if cwd is not None else None, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{argv[0]!r} not found on PATH.") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"'{' '.join(argv)}' failed (exit {exc.returncode}); see output above."
        ) from exc


class GitDependency(NamedTuple):
    """Resolved include/lib output of cloning + building a git dependency.

    Attributes:
        include: Path to the include directory, or None if none was found.
        lib: Path to the lib directory, or None (e.g. a header-only ``plain``
            checkout with no ``lib/``).
    """

    include: Optional[Path]
    lib: Optional[Path]


def _ziglang_invocation_prefix(project: Project) -> List[str]:
    """Return the argv prefix that runs ``python -m ziglang <tool>`` for ``project``.

    Mirrors :func:`zang.builder.ziglang_python`: a vendored project's bare
    ``"python"`` only resolves correctly inside ``uv run`` (it needs the
    project's own venv, which carries the ``ziglang`` dev dependency), so that
    case is wrapped in ``uv run --project <root> --no-sync``. The shared case
    already resolves to an absolute interpreter path, usable directly.
    """
    python = builder.ziglang_python(project.vendor_zig)
    if project.vendor_zig:
        return ["uv", "run", "--project", str(project.root), "--no-sync", python]
    return [python]


def _write_wrapper_script(dest: Path, argv_prefix: Sequence[str], subcommand: str) -> None:
    """Write a POSIX shell script at ``dest`` that execs ``<argv_prefix> -m ziglang <subcommand>``."""
    quoted_prefix = " ".join(shlex.quote(str(a)) for a in argv_prefix)
    dest.write_text(f'#!/bin/sh\nexec {quoted_prefix} -m ziglang {subcommand} "$@"\n')
    mode = dest.stat().st_mode
    dest.chmod(mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def clone(url: str, rev: Optional[str], dest: Path) -> None:
    """Clone ``url`` into ``dest`` and check out ``rev`` if given.

    Args:
        url: Git remote URL.
        rev: Branch, tag, or commit to check out; the repo's default branch
            if None.
        dest: Destination directory (must not already exist).

    Raises:
        RuntimeError: If git isn't on PATH or the clone/checkout fails.
    """
    _run([GIT, "clone", url, str(dest)])
    if rev:
        _run([GIT, "checkout", rev], cwd=dest)


def fetch_and_build(
    project: Project,
    url: str,
    rev: Optional[str],
    build_recipe: str,
    clone_dir: Path,
    install_dir: Path,
) -> GitDependency:
    """Clone ``url``, optionally build it with zig, and resolve include/lib dirs.

    Args:
        project: The zang project this dependency is being added to -- used
            to resolve the same shared-vs-vendored ``ziglang`` the rest of
            zang builds with.
        url: Git remote URL to clone.
        rev: Branch/tag/commit to check out, or None for the default branch.
        build_recipe: ``"cmake"`` (configure/build/install with zig as the
            compiler via generated wrapper scripts) or ``"plain"`` (no build
            step -- the repo already ships ``include/``/``lib/`` at its root,
            e.g. a header-only library).
        clone_dir: Where to clone the repo (must not already exist).
        install_dir: Where ``cmake --install`` stages its output (``cmake``
            recipe only; ignored for ``plain``).

    Returns:
        The resolved include/lib directories, or None for either that isn't
        found.

    Raises:
        RuntimeError: On an unsupported platform, an unknown ``build_recipe``,
            or any git/cmake failure.

    Note:
        Linux/macOS only for now -- CMake needs a single executable per
        compiler hook, so the ``cmake`` recipe generates POSIX shell wrapper
        scripts around ``<python> -m ziglang <tool>``. Windows needs ``.bat``
        equivalents plus a different generator story; tracked as follow-up
        rather than blocking this first pass (see issue #38).
    """
    if sys.platform == "win32":
        raise RuntimeError(
            "'add-c --git' isn't supported on Windows yet (CMake+zig wrapper-script "
            "wiring needs a .bat equivalent); see zang issue #38."
        )
    if build_recipe not in BUILD_RECIPES:
        raise RuntimeError(
            f"unknown --build recipe {build_recipe!r}; expected one of {BUILD_RECIPES}"
        )

    clone(url, rev, clone_dir)

    if build_recipe == "plain":
        include = clone_dir / "include"
        lib = clone_dir / "lib"
        return GitDependency(
            include=include if include.is_dir() else None,
            lib=lib if lib.is_dir() else None,
        )

    wrappers_dir = clone_dir.parent / f"{clone_dir.name}-zig-wrappers"
    wrappers_dir.mkdir(parents=True, exist_ok=True)
    prefix = _ziglang_invocation_prefix(project)
    cc = wrappers_dir / "zigcc"
    cxx = wrappers_dir / "zigcxx"
    ar = wrappers_dir / "zigar"
    _write_wrapper_script(cc, prefix, "cc")
    _write_wrapper_script(cxx, prefix, "c++")
    _write_wrapper_script(ar, prefix, "ar")

    build_dir = clone_dir.parent / f"{clone_dir.name}-build"
    _run(
        [
            CMAKE,
            "-S",
            str(clone_dir),
            "-B",
            str(build_dir),
            f"-DCMAKE_C_COMPILER={cc}",
            f"-DCMAKE_CXX_COMPILER={cxx}",
            f"-DCMAKE_AR={ar}",
            f"-DCMAKE_INSTALL_PREFIX={install_dir}",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED_LIBS=OFF",
        ]
    )
    _run([CMAKE, "--build", str(build_dir), "-j"])
    _run([CMAKE, "--install", str(build_dir)])

    include = install_dir / "include"
    lib = install_dir / "lib"
    if not lib.is_dir():
        lib64 = install_dir / "lib64"
        if lib64.is_dir():
            lib = lib64
    return GitDependency(
        include=include if include.is_dir() else None,
        lib=lib if lib.is_dir() else None,
    )
