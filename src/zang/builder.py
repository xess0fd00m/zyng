"""Compile the project's Cython extensions using zig as the C/C++ compiler.

The build never calls a system gcc/clang. Instead it points setuptools'
distutils compiler at the ``ziglang`` PyPI module by exporting compiler
environment variables, then runs the project's ``setup.py build_ext --inplace``
inside the project's uv venv.

Build data-flow:
    *.pyx --(cythonize in setup.py)--> *.c --(zig cc via env)--> *.so/*.pyd
    --> importable as ``<package>.<module>``

The Conan -> compiler bridge is separate: :mod:`zang.conan` produces include /
library / libraries lists which ``cli.build`` injects into the build env as the
``ZANG_INCLUDE_DIRS`` / ``ZANG_LIBRARY_DIRS`` / ``ZANG_LIBRARIES`` variables
(os.pathsep-separated). The generated ``setup.py`` reads those and applies them
to the ``Extension``. They are intentionally NOT set by :func:`zig_env`.
"""

from __future__ import annotations

import os
import sys
from typing import Optional

from zang import uvtool
from zang.project import Project

#: Compiler driver invocations. ``python`` is intentionally bare (not the tool's
#: ``sys.executable``): the build runs under ``uv run`` where ``python`` is the
#: project venv interpreter that carries the ``ziglang`` dev dependency. The
#: tool's own interpreter generally does NOT have ziglang installed.
_ZIG_CC = "python -m ziglang cc"
_ZIG_CXX = "python -m ziglang c++"
_ZIG_AR = "python -m ziglang ar"


def zig_env(target: Optional[str] = None, release: bool = False) -> dict[str, str]:
    """Return the environment overrides that make distutils compile with zig.

    The returned mapping is meant to be merged onto ``os.environ`` for the
    ``setup.py build_ext`` subprocess. It sets the four distutils compiler
    hooks plus optimisation flags:

        CC       = "python -m ziglang cc"
        CXX      = "python -m ziglang c++"
        LDSHARED = "python -m ziglang cc -shared"
        AR       = "python -m ziglang ar"
        CFLAGS   = "-O3" if release else "-O2"

    When ``target`` is given (cross-compilation), ``-target <triple>`` is
    appended to CC, CXX and LDSHARED.

    macOS caveat:
        On macOS the distutils default ``LDSHARED`` uses ``-bundle
        -undefined dynamic_lookup`` rather than ``-shared``. Because we
        override ``LDSHARED`` wholesale, the override must itself carry
        ``-undefined dynamic_lookup`` (and zig accepts ``-shared`` there). The
        caller is responsible for appending the macOS-specific flags when
        ``sys.platform == "darwin"`` so that Python extension symbols resolve
        lazily against the host interpreter.

    Args:
        target: Optional zig target triple for cross-compilation.
        release: When True, optimise with ``-O3`` instead of ``-O2``.

    Returns:
        A ``dict[str, str]`` of environment variable overrides.
    """
    cc = _ZIG_CC
    cxx = _ZIG_CXX
    ldshared = f"{_ZIG_CC} -shared"

    if target:
        suffix = f" -target {target}"
        cc += suffix
        cxx += suffix
        ldshared += suffix

    if sys.platform == "darwin":
        # distutils' default macOS LDSHARED relies on lazy symbol resolution
        # against the host interpreter; preserve that since we override it.
        ldshared += " -undefined dynamic_lookup"

    return {
        "CC": cc,
        "CXX": cxx,
        "LDSHARED": ldshared,
        "AR": _ZIG_AR,
        "CFLAGS": "-O3" if release else "-O2",
    }


def compile_env(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
) -> dict[str, str]:
    """Return the full compile environment for ``project``.

    Combines :func:`zig_env` with Conan-resolved flags (when ``with_c`` is
    True) and git dependency flags (when ``[[tool.zang.git_deps]]`` entries
    exist). Both flag sources use the same ``ZANG_*`` env var mechanism so
    ``setup.py`` sees a single merged view regardless of origin.
    """
    env = zig_env(target=target, release=release)

    include_dirs: list[str] = []
    library_dirs: list[str] = []
    libraries: list[str] = []

    if project.c_dependencies:
        from zang import conan

        cf = conan.load_flags(project)
        include_dirs.extend(cf.include_dirs)
        library_dirs.extend(cf.library_dirs)
        libraries.extend(cf.libraries)

    from zang import gitdeps

    gf = gitdeps.load_flags(project)
    include_dirs.extend(gf.include_dirs)
    library_dirs.extend(gf.library_dirs)
    libraries.extend(gf.libraries)

    if include_dirs or library_dirs or libraries:
        env = {
            **env,
            "ZANG_INCLUDE_DIRS": os.pathsep.join(include_dirs),
            "ZANG_LIBRARY_DIRS": os.pathsep.join(library_dirs),
            "ZANG_LIBRARIES": os.pathsep.join(libraries),
        }

    return env


def build(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
) -> None:
    """Compile ``project``'s extensions in place using the zig environment.

    Orchestrates ``uv run python setup.py build_ext --inplace`` with the
    environment from :func:`compile_env` merged on top of the current
    environment.

    Args:
        project: The project to build.
        release: Build optimised (``-O3``) when True.
        target: Optional zig target triple for cross-compilation.

    Raises:
        subprocess.CalledProcessError: If the build subprocess fails.
    """
    uvtool.run(
        project.root,
        ["python", "setup.py", "build_ext", "--inplace"],
        env=compile_env(project, release=release, target=target),
    )


def dist(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
    sdist: bool = True,
    wheel: bool = True,
) -> None:
    """Build a redistributable sdist and/or wheel, compiled with zig.

    Wraps ``uv build`` with the same zig :func:`compile_env` used by
    :func:`build`, so the wheel's C compilation goes through ``ziglang``
    instead of a system gcc/clang. ``ziglang`` is already declared in the
    generated project's ``[build-system].requires``, so it is available inside
    uv's isolated build environment where the env vars take effect.

    Args:
        project: The project to package.
        release: Build optimised (``-O3``) when True.
        target: Optional zig target triple for cross-compilation.
        sdist: Build the source distribution when True.
        wheel: Build the wheel when True.

    Raises:
        subprocess.CalledProcessError: If the build subprocess fails.
    """
    uvtool.build_dist(
        project.root,
        env=compile_env(project, release=release, target=target),
        sdist=sdist,
        wheel=wheel,
    )
