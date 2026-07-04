"""Compile the project's Cython extensions using zig as the C/C++ compiler.

The build never calls a system gcc/clang. Instead it points setuptools'
distutils compiler at the ``ziglang`` PyPI module by exporting compiler
environment variables, then runs the project's ``setup.py build_ext --inplace``
inside the project's uv venv.

Build data-flow:
    *.pyx --(cythonize in setup.py)--> *.c --(zig cc via env)--> *.so/*.pyd
    --> importable as ``<package>.<module>``

C/C++ dependency flags (``include``/``lib``/``libraries`` from ``zang add-c``)
are read directly out of ``[tool.zang.c-dependencies]`` by the generated
``setup.py`` itself -- there is no environment-variable bridge for them, so
:func:`compile_env` only ever needs to supply the zig compiler environment.
"""

from __future__ import annotations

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


def zig_env(target: Optional[str] = None, release: bool = False) -> "dict[str, str]":
    """Return the environment overrides that make distutils compile with zig.

    The returned mapping is meant to be merged onto ``os.environ`` for the
    ``setup.py build_ext`` subprocess. It sets the distutils compiler hooks
    plus optimisation flags:

        CC          = "python -m ziglang cc"
        CXX         = "python -m ziglang c++"
        LDSHARED    = "python -m ziglang cc -shared"
        LDCXXSHARED = "python -m ziglang c++ -shared"
        AR          = "python -m ziglang ar"
        ARFLAGS     = "rcs"
        CFLAGS      = "-O3" if release else "-O2"

    When ``target`` is given (cross-compilation), ``-target <triple>`` is
    appended to CC, CXX, LDSHARED and LDCXXSHARED.

    macOS caveat:
        On macOS the distutils default ``LDSHARED``/``LDCXXSHARED`` use
        ``-bundle -undefined dynamic_lookup`` rather than ``-shared``. Because
        we override both wholesale, the overrides must themselves carry
        ``-undefined dynamic_lookup`` (and zig accepts ``-shared`` there) so
        that Python extension symbols resolve lazily against the host
        interpreter.

    Windows caveat:
        distutils' ``customize_compiler`` unconditionally builds an archiver
        string as ``AR + ' ' + os.environ.get('ARFLAGS', <sysconfig default>)``.
        Windows' sysconfig has no ``ARFLAGS`` entry at all (it's a POSIX
        Makefile concept), so without an explicit ``ARFLAGS`` env var that
        falls back to ``None`` and the concatenation raises a ``TypeError``
        before the build ever gets to invoke a compiler. Exporting ``ARFLAGS``
        ourselves guarantees a real string on every platform.

    Args:
        target: Optional zig target triple for cross-compilation.
        release: When True, optimise with ``-O3`` instead of ``-O2``.

    Returns:
        A ``dict[str, str]`` of environment variable overrides.
    """
    cc = _ZIG_CC
    cxx = _ZIG_CXX
    ldshared = f"{_ZIG_CC} -shared"
    ldcxxshared = f"{_ZIG_CXX} -shared"

    if target:
        suffix = f" -target {target}"
        cc += suffix
        cxx += suffix
        ldshared += suffix
        ldcxxshared += suffix

    if sys.platform == "darwin":
        ldshared += " -undefined dynamic_lookup"
        ldcxxshared += " -undefined dynamic_lookup"

    return {
        "CC": cc,
        "CXX": cxx,
        "LDSHARED": ldshared,
        "LDCXXSHARED": ldcxxshared,
        "AR": _ZIG_AR,
        "ARFLAGS": "rcs",
        "CFLAGS": "-O3" if release else "-O2",
    }


def compile_env(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
) -> "dict[str, str]":
    """Return the full compile environment for ``project``.

    Currently just :func:`zig_env` -- kept as its own function (rather than
    inlining the call at each call site) so a future project-scoped override
    has a single seam to land in.

    Args:
        project: The project about to be built (unused today, see above).
        release: Build optimised (``-O3``) when True.
        target: Optional zig target triple for cross-compilation.

    Returns:
        A ``dict[str, str]`` of environment variable overrides.
    """
    del project  # not yet used; kept for signature stability
    return zig_env(target=target, release=release)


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
