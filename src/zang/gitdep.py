"""Clone + build a C/C++ dependency from git for ``zang add-c --git``.

Builds go through zig -- the same guarantee ``zang build`` gives the Cython
extension itself, no system gcc/clang/MSVC -- by pointing the build system's
compiler hooks at tiny generated wrapper scripts that ``exec`` the same
``<python> -m ziglang <tool>`` invocation :func:`zang.builder.zig_env` uses,
resolved via :func:`zang.builder.ziglang_python` so shared-vs-vendored
``ziglang`` works identically to the rest of zang. CMake requires
``CMAKE_<LANG>_COMPILER`` to be a single executable (no embedded arguments),
which is why a wrapper script is needed at all -- verified empirically:
passing ``"<python> -m ziglang cc"`` directly is not accepted.

Linux/macOS only for this first pass -- see :func:`fetch_and_build`.
"""

from __future__ import annotations

import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from zang import builder
from zang.project import Project

GIT = "git"
CMAKE = "cmake"
AUTORECONF = "autoreconf"

#: ``--build`` recipes ``add-c --git`` understands.
BUILD_RECIPES = ("cmake", "configure", "plain")


def _run(argv: Sequence[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Run a subprocess -- the single choke point for this module's shell-outs."""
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
        build_recipe: The recipe actually used -- either the caller's
            explicit choice, or whichever :func:`_detect_build_recipe` picked
            when the caller passed None.
    """

    include: Optional[Path]
    lib: Optional[Path]
    build_recipe: str


def _detect_build_recipe(clone_dir: Path) -> str:
    """Infer a --build recipe by probing ``clone_dir`` for build-system files.

    CMakeLists.txt -> ``"cmake"``; configure/configure.ac/configure.in ->
    ``"configure"``; otherwise ``"plain"`` (e.g. a header-only repo that
    already ships ``include/``/``lib/`` at its root).
    """
    if (clone_dir / "CMakeLists.txt").is_file():
        return "cmake"
    if any((clone_dir / f).is_file() for f in ("configure", "configure.ac", "configure.in")):
        return "configure"
    return "plain"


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


def _write_zig_wrappers(
    project: Project, wrappers_dir: Path, tools: Dict[str, str]
) -> Dict[str, Path]:
    """Write one wrapper script per ``{key: ziglang-subcommand}`` in ``tools``.

    Returns a ``{key: wrapper_path}`` mapping, e.g. ``{"cc": .../zigcc}``.
    """
    wrappers_dir.mkdir(parents=True, exist_ok=True)
    prefix = _ziglang_invocation_prefix(project)
    paths = {}
    for key, subcommand in tools.items():
        dest = wrappers_dir / f"zig{key}"
        _write_wrapper_script(dest, prefix, subcommand)
        paths[key] = dest
    return paths


def _resolve_install_dirs(install_dir: Path) -> Tuple[Optional[Path], Optional[Path]]:
    """Resolve ``include``/``lib`` under a ``make install``/``cmake --install`` prefix.

    Falls back to ``lib64`` (common on RPM-based distros' autotools/cmake
    installs) when ``lib`` isn't present.
    """
    include = install_dir / "include"
    lib = install_dir / "lib"
    if not lib.is_dir():
        lib64 = install_dir / "lib64"
        if lib64.is_dir():
            lib = lib64
    return (
        include if include.is_dir() else None,
        lib if lib.is_dir() else None,
    )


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


def _build_cmake(project: Project, clone_dir: Path, install_dir: Path) -> None:
    """Configure/build/install ``clone_dir`` with CMake, compiled with zig."""
    if not (clone_dir / "CMakeLists.txt").is_file():
        raise RuntimeError(
            f"no CMakeLists.txt found in {clone_dir} -- if this repo uses Autotools "
            "try --build configure, or --build plain if it already ships include/ "
            "and lib/ at its root"
        )

    wrappers = _write_zig_wrappers(
        project, clone_dir.parent / f"{clone_dir.name}-zig-wrappers", {"cc": "cc", "cxx": "c++", "ar": "ar"}
    )

    build_dir = clone_dir.parent / f"{clone_dir.name}-build"
    _run(
        [
            CMAKE,
            "-S",
            str(clone_dir),
            "-B",
            str(build_dir),
            f"-DCMAKE_C_COMPILER={wrappers['cc']}",
            f"-DCMAKE_CXX_COMPILER={wrappers['cxx']}",
            f"-DCMAKE_AR={wrappers['ar']}",
            f"-DCMAKE_INSTALL_PREFIX={install_dir}",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED_LIBS=OFF",
        ]
    )
    _run([CMAKE, "--build", str(build_dir), "-j"])
    _run([CMAKE, "--install", str(build_dir)])


def _build_configure(project: Project, clone_dir: Path, install_dir: Path) -> None:
    """Configure/build/install ``clone_dir`` with GNU Autotools, compiled with zig.

    Bootstraps ``configure`` via ``autoreconf -fi`` first if it isn't already
    present -- a released source tarball usually ships a generated
    ``configure``, but a raw git checkout usually only has
    ``configure.ac``/``configure.in`` and needs bootstrapping. Requires
    ``autoreconf`` on PATH for that case only.

    Note:
        Bootstrapping only goes as far as ``autoreconf -fi`` itself needs --
        a project whose ``configure.ac`` depends on further tooling (e.g. the
        legacy `intltool`, still required by some older projects) will still
        fail, with autoreconf's own clear error naming the missing macro/tool.
        That's a real constraint of the project being built, not something
        this recipe can paper over.
    """
    configure = clone_dir / "configure"
    if not configure.is_file():
        if not any((clone_dir / f).is_file() for f in ("configure.ac", "configure.in")):
            raise RuntimeError(
                f"no configure, configure.ac, or configure.in found in {clone_dir} -- "
                "doesn't look like an Autotools project"
            )
        _run([AUTORECONF, "-fi"], cwd=clone_dir)

    wrappers = _write_zig_wrappers(
        project,
        clone_dir.parent / f"{clone_dir.name}-zig-wrappers",
        {"cc": "cc", "cxx": "c++", "ar": "ar", "ranlib": "ranlib"},
    )

    _run(
        [
            str(configure),
            f"--prefix={install_dir}",
            "--enable-static",
            "--disable-shared",
            f"CC={wrappers['cc']}",
            f"CXX={wrappers['cxx']}",
            f"AR={wrappers['ar']}",
            f"RANLIB={wrappers['ranlib']}",
        ],
        cwd=clone_dir,
    )
    _run(["make"], cwd=clone_dir)
    _run(["make", "install"], cwd=clone_dir)


def fetch_and_build(
    project: Project,
    url: str,
    rev: Optional[str],
    build_recipe: Optional[str],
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
        build_recipe: ``"cmake"`` or ``"configure"`` (build with zig as the
            compiler via generated wrapper scripts) or ``"plain"`` (no build
            step -- the repo already ships ``include/``/``lib/`` at its root,
            e.g. a header-only library). None auto-detects by probing the
            clone via :func:`_detect_build_recipe`.
        clone_dir: Where to clone the repo (must not already exist).
        install_dir: Where the build installs its output (``cmake``/
            ``configure`` recipes only; ignored for ``plain``).

    Returns:
        The resolved include/lib directories (None for either that isn't
        found), and the build recipe actually used.

    Raises:
        RuntimeError: On an unsupported platform, an unknown ``build_recipe``,
            or any git/cmake/autoreconf/configure/make failure.

    Note:
        Linux/macOS only for now -- both build recipes need a single
        executable per compiler hook, so they generate POSIX shell wrapper
        scripts around ``<python> -m ziglang <tool>``. Windows needs ``.bat``
        equivalents plus a different generator/shell story; tracked as
        follow-up rather than blocking this first pass (see issue #38).
    """
    if sys.platform == "win32":
        raise RuntimeError(
            "'add-c --git' isn't supported on Windows yet (the zig wrapper-script "
            "wiring needs a .bat equivalent); see zang issue #38."
        )
    if build_recipe is not None and build_recipe not in BUILD_RECIPES:
        raise RuntimeError(
            f"unknown --build recipe {build_recipe!r}; expected one of {BUILD_RECIPES}"
        )

    clone(url, rev, clone_dir)

    if build_recipe is None:
        build_recipe = _detect_build_recipe(clone_dir)

    if build_recipe == "plain":
        include = clone_dir / "include"
        lib = clone_dir / "lib"
        return GitDependency(
            include=include if include.is_dir() else None,
            lib=lib if lib.is_dir() else None,
            build_recipe=build_recipe,
        )

    if build_recipe == "configure":
        _build_configure(project, clone_dir, install_dir)
    else:
        _build_cmake(project, clone_dir, install_dir)

    include, lib = _resolve_install_dirs(install_dir)
    return GitDependency(include=include, lib=lib, build_recipe=build_recipe)
