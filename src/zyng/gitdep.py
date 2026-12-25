"""Clone + build a C/C++ dependency from git for ``zyng add-c --git``.

Builds go through zig -- the same guarantee ``zyng build`` gives the Cython
extension itself, no system gcc/clang/MSVC -- by pointing the build system's
compiler hooks at tiny generated wrapper scripts. The C/C++ compiler wrappers
run :mod:`zyng.zigcc` (which translates flags ``zig cc`` rejects); ``ar`` and
``ranlib`` run ``<python> -m ziglang <tool>``. Shared-vs-vendored ``ziglang``
is resolved via :func:`zyng.builder.ziglang_python`, identically to the rest of
zyng. CMake requires ``CMAKE_<LANG>_COMPILER`` to be a single executable (no
embedded arguments), which is why a wrapper script is needed at all -- verified
empirically: passing ``"<python> -m ziglang cc"`` directly is not accepted.

``--build cmake`` works natively on Windows too (a ``.bat`` wrapper instead of
a POSIX shell script, plus forcing CMake's ``Ninja`` generator since zig cc/ar
don't speak the default generator's MSVC-flavoured conventions); ``--build
configure`` does not (GNU Autotools isn't a native Windows toolchain) -- see
:func:`fetch_and_build`.
"""

from __future__ import annotations

import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from zyng import builder
from zyng.project import Project

GIT = "git"
CMAKE = "cmake"
AUTORECONF = "autoreconf"

#: ``--build`` recipes ``add-c --git`` understands.
BUILD_RECIPES = ("cmake", "configure", "plain")

#: zig target triple -> GNU Autoconf ``--host`` triple, for ``--build configure``
#: cross-compilation. zig's ``<arch>-<os>-<abi>`` triples don't match GNU's
#: ``<arch>-<vendor>-<os>[-<abi>]`` convention, so this is an explicit,
#: deliberately small table -- an unmapped target is a clear error rather than
#: a silently wrong ``--host=`` guess.
_AUTOCONF_HOST_TRIPLES = {
    "x86_64-windows-gnu": "x86_64-w64-mingw32",
    "aarch64-windows-gnu": "aarch64-w64-mingw32",
    "x86_64-linux-gnu": "x86_64-linux-gnu",
    "aarch64-linux-gnu": "aarch64-linux-gnu",
    "x86_64-macos": "x86_64-apple-darwin",
    "aarch64-macos": "aarch64-apple-darwin",
}

#: zig target triple's OS component -> CMake's CMAKE_SYSTEM_NAME.
_CMAKE_SYSTEM_NAMES = {
    "windows": "Windows",
    "linux": "Linux",
    "macos": "Darwin",
}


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

    Mirrors :func:`zyng.builder.ziglang_python`: a vendored project's bare
    ``"python"`` only resolves correctly inside ``uv run`` (it needs the
    project's own venv, which carries the ``ziglang`` dev dependency), so that
    case is wrapped in ``uv run --project <root> --no-sync``. The shared case
    already resolves to an absolute interpreter path, usable directly.
    """
    python = builder.ziglang_python(project.vendor_zig)
    if project.vendor_zig:
        return ["uv", "run", "--project", str(project.root), "--no-sync", python]
    return [python]


def _zig_path(project: Project) -> str:
    """Return the path of the zig binary in ``project``'s ``ziglang`` (shared or vendored)."""
    code = "import os, ziglang; print(os.path.dirname(ziglang.__file__))"
    argv = [*_ziglang_invocation_prefix(project), "-c", code]
    try:
        proc = subprocess.run(argv, check=True, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", None) or str(exc)).strip()
        raise RuntimeError(f"couldn't locate zig in the ziglang package: {detail}") from exc
    exe = "zig.exe" if sys.platform == "win32" else "zig"
    return str(Path(proc.stdout.strip()) / exe)


def _write_wrapper_script(
    dest: Path, argv: Sequence[str], env: Optional[Dict[str, str]] = None
) -> Path:
    """Write a wrapper script at (or near) ``dest`` running ``argv`` plus its own arguments.

    POSIX shell (``exec``) on Linux/macOS; a ``.bat`` file (forwarding args and
    the exit code, since batch can't ``exec``-replace the process) on Windows.
    ``env`` is set inside the script, so it holds however the build system
    calls the wrapper.

    Returns the actual path written (``dest`` plus ``.bat`` on Windows).
    """
    env = env or {}
    if sys.platform == "win32":
        dest = dest.with_name(dest.name + ".bat")
        lines = ["@echo off", "setlocal"]
        lines += [f'set "{key}={value}"' for key, value in env.items()]
        lines.append(f"{subprocess.list2cmdline([str(a) for a in argv])} %*")
        dest.write_bytes("".join(f"{line}\r\n" for line in lines).encode())
        return dest
    lines = ["#!/bin/sh"]
    lines += [f"export {key}={shlex.quote(value)}" for key, value in env.items()]
    lines.append(f'exec {" ".join(shlex.quote(str(a)) for a in argv)} "$@"')
    dest.write_text("\n".join(lines) + "\n")
    mode = dest.stat().st_mode
    dest.chmod(mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return dest


def write_zig_wrappers(
    project: Project, wrappers_dir: Path, tools: Dict[str, str], target: Optional[str] = None
) -> Dict[str, Path]:
    """Write one wrapper script per ``{key: zig-subcommand}`` in ``tools``.

    ``cc``/``c++`` go through :mod:`zyng.zigcc`, which translates the flags zig
    rejects and applies ``target``; ``ar``/``ranlib`` run zig directly and
    take no target.

    Returns a ``{key: wrapper_path}`` mapping, e.g. ``{"cc": .../zigcc}``.
    """
    wrappers_dir.mkdir(parents=True, exist_ok=True)
    paths = {}
    compilers = {"cc", "c++"} & set(tools.values())
    zig = _zig_path(project) if compilers else ""
    for key, subcommand in tools.items():
        if subcommand in ("cc", "c++"):
            argv = [sys.executable, "-m", "zyng.zigcc", subcommand]
            # ZYNG_TARGET is set even when empty, so an inherited one can't
            # silently cross-compile a build meant for the host.
            env = {"ZYNG_ZIG": zig, "ZYNG_TARGET": target or "", "ZYNG_CC_NO_WERROR": "1"}
        else:
            argv = [*_ziglang_invocation_prefix(project), "-m", "ziglang", subcommand]
            env = {}
        paths[key] = _write_wrapper_script(wrappers_dir / f"zig{key}", argv, env)
    return paths


def _cmake_system_name(target: str) -> str:
    """Map a zig target triple's OS component to CMake's ``CMAKE_SYSTEM_NAME``."""
    os_part = target.split("-")[1] if target.count("-") >= 1 else target
    return _CMAKE_SYSTEM_NAMES.get(os_part, os_part.capitalize())


def _cmake_system_processor(target: str) -> str:
    """Return a zig target triple's arch component, for ``CMAKE_SYSTEM_PROCESSOR``."""
    return target.split("-")[0]


def _autoconf_host_triple(target: str) -> str:
    """Map a zig target triple to the GNU Autoconf ``--host`` triple it corresponds to.

    Raises RuntimeError for anything not in :data:`_AUTOCONF_HOST_TRIPLES` --
    an unmapped target is a clear error, not a silently wrong ``--host=`` guess.
    """
    try:
        return _AUTOCONF_HOST_TRIPLES[target]
    except KeyError:
        raise RuntimeError(
            f"don't know the GNU Autotools --host triple for zig target {target!r}; "
            f"--build configure supports --target for: {sorted(_AUTOCONF_HOST_TRIPLES)}"
        ) from None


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


def _build_cmake(
    project: Project,
    clone_dir: Path,
    install_dir: Path,
    target: Optional[str] = None,
    options: Sequence[str] = (),
) -> None:
    """Configure/build/install ``clone_dir`` with CMake, compiled with zig.

    Works natively on Windows: the wrapper scripts become ``.bat`` files (see
    :func:`_write_wrapper_script`) and the generator is forced to ``Ninja``,
    since CMake's default Windows generator expects an MSVC-flavoured
    compiler, not zig cc/ar's clang/GNU-style invocation.
    """
    if not (clone_dir / "CMakeLists.txt").is_file():
        raise RuntimeError(
            f"no CMakeLists.txt found in {clone_dir} -- if this repo uses Autotools "
            "try --build configure, or --build plain if it already ships include/ "
            "and lib/ at its root"
        )

    # -target only applies to the compilers -- zig ar just packs already-compiled
    # objects into an archive and doesn't accept (or need) a target triple.
    wrappers_dir = clone_dir.parent / f"{clone_dir.name}-zig-wrappers"
    wrappers = write_zig_wrappers(
        project, wrappers_dir, {"cc": "cc", "cxx": "c++"}, target=project.zig_target(target)
    )
    wrappers.update(write_zig_wrappers(project, wrappers_dir, {"ar": "ar"}))

    build_dir = clone_dir.parent / f"{clone_dir.name}-build"
    cmake_args = [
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
        # CMake 4 refuses projects that declare support for CMake < 3.5.
        "-DCMAKE_POLICY_VERSION_MINIMUM=3.5",
        "-DBUILD_SHARED_LIBS=OFF",
        "-DBUILD_TESTING=OFF",
        *(f"-D{option}" for option in options),
    ]
    if target:
        # Puts CMake in proper cross-compiling mode (CMAKE_CROSSCOMPILING=TRUE),
        # which skips TRY_RUN checks that would otherwise try to execute a
        # target-arch binary on the host.
        cmake_args += [
            f"-DCMAKE_SYSTEM_NAME={_cmake_system_name(target)}",
            f"-DCMAKE_SYSTEM_PROCESSOR={_cmake_system_processor(target)}",
        ]
    if sys.platform == "win32":
        cmake_args += ["-G", "Ninja"]
    _run(cmake_args)
    _run([CMAKE, "--build", str(build_dir), "-j"])
    _run([CMAKE, "--install", str(build_dir)])


#: Appended to any failure while actually running the ``configure`` recipe's
#: bootstrap/build steps (autoreconf/configure/make/make install) -- a
#: project's own configure.ac can need arbitrary further tooling or patching
#: (verified against a real-world repro needing both ``intltool`` and, after
#: that, a gettext macro modern GNU gettext no longer ships at all), which
#: isn't something this recipe can chase case by case.
_MANUAL_BUILD_HINT = (
    " -- if this project's Autotools setup can't be bootstrapped/built "
    "automatically, build it manually outside zyng (clone it yourself, patch "
    "configure.ac/configure.in if needed, run configure/make/make install), "
    "then vendor the result with 'zyng add-c --include DIR --lib DIR' instead "
    "of --build configure."
)


def _run_configure_step(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run one bootstrap/build step of the ``configure`` recipe.

    Appends :data:`_MANUAL_BUILD_HINT` to the failure instead of leaving the
    caller to guess what to do about an Autotools project that won't
    bootstrap or build cleanly.
    """
    try:
        return _run(argv, cwd=cwd)
    except RuntimeError as exc:
        raise RuntimeError(f"{exc}{_MANUAL_BUILD_HINT}") from exc


def _build_configure(
    project: Project, clone_dir: Path, install_dir: Path, target: Optional[str] = None
) -> None:
    """Configure/build/install ``clone_dir`` with GNU Autotools, compiled with zig.

    Bootstraps ``configure`` via ``autoreconf -fi`` first if it isn't already
    present -- a released source tarball usually ships a generated
    ``configure``, but a raw git checkout usually only has
    ``configure.ac``/``configure.in`` and needs bootstrapping. Requires
    ``autoreconf`` on PATH for that case only.

    Note:
        Bootstrapping only goes as far as ``autoreconf -fi`` itself needs --
        a project whose ``configure.ac`` depends on further tooling will still
        fail, with autoreconf's own clear error naming the missing macro/tool
        plus a generic suggestion to build it manually instead (see
        :data:`_MANUAL_BUILD_HINT`). That's a real constraint of the project
        being built, not something this recipe can paper over.
    """
    configure = clone_dir / "configure"
    if not configure.is_file():
        if not any((clone_dir / f).is_file() for f in ("configure.ac", "configure.in")):
            raise RuntimeError(
                f"no configure, configure.ac, or configure.in found in {clone_dir} -- "
                "doesn't look like an Autotools project"
            )
        _run_configure_step([AUTORECONF, "-fi"], cwd=clone_dir)

    # -target only applies to the compilers -- zig ar/ranlib just operate on
    # already-compiled objects and don't accept (or need) a target triple.
    wrappers_dir = clone_dir.parent / f"{clone_dir.name}-zig-wrappers"
    wrappers = write_zig_wrappers(
        project, wrappers_dir, {"cc": "cc", "cxx": "c++"}, target=project.zig_target(target)
    )
    wrappers.update(write_zig_wrappers(project, wrappers_dir, {"ar": "ar", "ranlib": "ranlib"}))

    configure_args = [
        str(configure),
        f"--prefix={install_dir}",
        "--enable-static",
        "--disable-shared",
        f"CC={wrappers['cc']}",
        f"CXX={wrappers['cxx']}",
        f"AR={wrappers['ar']}",
        f"RANLIB={wrappers['ranlib']}",
    ]
    if target:
        configure_args.append(f"--host={_autoconf_host_triple(target)}")
    _run_configure_step(configure_args, cwd=clone_dir)
    _run_configure_step(["make"], cwd=clone_dir)
    _run_configure_step(["make", "install"], cwd=clone_dir)


def _reject_configure_on_windows(build_recipe: str) -> None:
    if sys.platform == "win32" and build_recipe == "configure":
        raise RuntimeError(
            "'--build configure' isn't supported natively on Windows (GNU Autotools -- "
            "autoreconf/configure/make -- aren't native Windows tools). Run zyng inside "
            "MSYS2 or WSL for this dependency, or use --build cmake/plain if the project "
            "supports one of those instead."
        )


def fetch_and_build(
    project: Project,
    url: str,
    rev: Optional[str],
    build_recipe: Optional[str],
    clone_dir: Path,
    install_dir: Path,
    target: Optional[str] = None,
    cmake_options: Sequence[str] = (),
) -> GitDependency:
    """Clone ``url``, optionally build it with zig, and resolve include/lib dirs.

    Args:
        project: The zyng project this dependency is being added to -- used
            to resolve the same shared-vs-vendored ``ziglang`` the rest of
            zyng builds with.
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
        target: Optional zig target triple to cross-compile this dependency
            for (e.g. ``"x86_64-windows-gnu"``). Baked into the generated
            wrapper scripts as a fixed ``-target`` argument; also drives
            CMake's ``CMAKE_SYSTEM_NAME``/``CMAKE_SYSTEM_PROCESSOR`` (cmake
            recipe) or ``--host=`` (configure recipe, via a small zig-triple
            -> GNU-triple table). Meaningless with ``"plain"`` (nothing gets
            compiled) -- rejected as an error rather than silently ignored.
        cmake_options: CMake variables to set, as ``NAME=VALUE``.

    Returns:
        The resolved include/lib directories (None for either that isn't
        found), and the build recipe actually used.

    Raises:
        RuntimeError: On an unknown ``build_recipe``, ``--build configure`` on
            Windows, ``target`` combined with ``build_recipe="plain"``, an
            unmapped cross-compile ``target`` for the ``configure`` recipe, or
            any git/cmake/autoreconf/configure/make failure.

    Note:
        ``cmake`` works natively on Windows (see :func:`_build_cmake`);
        ``configure`` does not and is rejected with a clear error instead of
        failing confusingly partway through.
    """
    if build_recipe is not None and build_recipe not in BUILD_RECIPES:
        raise RuntimeError(
            f"unknown --build recipe {build_recipe!r}; expected one of {BUILD_RECIPES}"
        )
    if build_recipe is not None:
        _reject_configure_on_windows(build_recipe)

    clone(url, rev, clone_dir)

    if build_recipe is None:
        build_recipe = _detect_build_recipe(clone_dir)
        _reject_configure_on_windows(build_recipe)

    if cmake_options and build_recipe != "cmake":
        raise RuntimeError(f"--cmake-option only applies to CMake projects, not {build_recipe!r}.")

    if build_recipe == "plain":
        if target is not None:
            raise RuntimeError(
                "--target has no effect with --build plain (nothing gets compiled); omit it."
            )
        include = clone_dir / "include"
        lib = clone_dir / "lib"
        return GitDependency(
            include=include if include.is_dir() else None,
            lib=lib if lib.is_dir() else None,
            build_recipe=build_recipe,
        )

    if build_recipe == "configure":
        _build_configure(project, clone_dir, install_dir, target=target)
    else:
        _build_cmake(project, clone_dir, install_dir, target=target, options=cmake_options)

    include, lib = _resolve_install_dirs(install_dir)
    return GitDependency(include=include, lib=lib, build_recipe=build_recipe)
