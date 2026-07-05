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

Two ways a project can get ``ziglang``, per its ``[tool.zang] vendor-zig``
flag:

* **shared (default)** -- one ``ziglang`` env, installed once via
  ``uv tool install`` and reused by every zang project, avoiding a ~20,000
  file reinstall (the ``ziglang`` wheel bundles the full zig toolchain) on
  every ``zang new``/``zang build``. :func:`ziglang_python` resolves an
  absolute path to that shared env's interpreter.
* **vendored** (``--vendor-zig``) -- ``ziglang`` is a pinned dev dependency
  of the project itself, installed into its own venv, exactly as zang did
  before this shared-install support existed.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

from zang import uvtool
from zang.project import Project

#: Version constraint used both for the vendored dev-dependency (see
#: ``pyproject.toml.j2``) and the shared ``uv tool install`` env, so the two
#: modes start from the same floor.
ZIGLANG_SPEC = "ziglang>=0.13"


def ziglang_python(vendor_zig: bool) -> str:
    """Return the python invocation to use for ``-m ziglang ...`` calls.

    Args:
        vendor_zig: Whether the project vendors its own ``ziglang`` dev
            dependency.

    Returns:
        ``"python"`` for vendored projects -- resolved by ``uv run`` inside
        the project's own venv, which carries the ``ziglang`` dependency.
        Otherwise an absolute path to the shared ``uv tool install ziglang``
        env's interpreter, installing it first if this is the first time
        any project has needed it. Backslashes are normalised to forward
        slashes (see the "Windows caveat" on :func:`zig_env`'s CC/CXX/AR
        strings going through distutils' backslash-eating ``split_quoted``).
    """
    if vendor_zig:
        return "python"
    # distutils' set_executables() runs CC/CXX/AR strings through
    # split_quoted(), which follows Unix shell-like backslash-escape rules
    # and silently *strips* every backslash (e.g. "C:\Users\...\python.exe"
    # becomes "C:UsersPython.exe"). Windows accepts forward slashes just as
    # well and split_quoted() leaves them untouched, so normalize here --
    # same fix as sys.executable gets in _zang_build.py.j2.
    return str(_shared_ziglang_python()).replace("\\", "/")


def _shared_ziglang_python() -> Path:
    """Return the interpreter path inside the shared ``ziglang`` tool env, installing it if missing."""
    bin_dir = "Scripts" if sys.platform == "win32" else "bin"
    exe = "python.exe" if sys.platform == "win32" else "python"
    python_path = uvtool.tool_dir() / "ziglang" / bin_dir / exe
    if not python_path.exists():
        uvtool.tool_install(ZIGLANG_SPEC)
    return python_path


def zig_env(
    target: Optional[str] = None, release: bool = False, python: str = "python"
) -> "dict[str, str]":
    """Return the environment overrides that make distutils compile with zig.

    The returned mapping is meant to be merged onto ``os.environ`` for the
    ``setup.py build_ext`` subprocess. It sets the distutils compiler hooks
    plus optimisation flags:

        CC          = "<python> -m ziglang cc"
        CXX         = "<python> -m ziglang c++"
        LDSHARED    = "<python> -m ziglang cc -shared"
        LDCXXSHARED = "<python> -m ziglang c++ -shared"
        AR          = "<python> -m ziglang ar"
        ARFLAGS     = "rcs"
        CFLAGS      = "-O3" if release else "-O2"

    where ``<python>`` is the ``python`` argument -- see :func:`ziglang_python`
    for how callers resolve it (bare ``"python"``, run under ``uv run``, for a
    vendored ``ziglang``; an absolute interpreter path for the shared env
    otherwise, since that must work regardless of which venv is active).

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
    cc = f"{python} -m ziglang cc"
    cxx = f"{python} -m ziglang c++"
    ar = f"{python} -m ziglang ar"
    ldshared = f"{cc} -shared"
    ldcxxshared = f"{cxx} -shared"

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
        "AR": ar,
        "ARFLAGS": "rcs",
        "CFLAGS": "-O3" if release else "-O2",
    }


def compile_env(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
) -> "dict[str, str]":
    """Return the full compile environment for ``project``.

    Args:
        project: The project about to be built; its ``vendor_zig`` flag
            selects which ``ziglang`` (shared or vendored) supplies the
            compiler -- see :func:`ziglang_python`.
        release: Build optimised (``-O3``) when True.
        target: Optional zig target triple for cross-compilation.

    Returns:
        A ``dict[str, str]`` of environment variable overrides.
    """
    return zig_env(target=target, release=release, python=ziglang_python(project.vendor_zig))


def build(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
) -> None:
    """Compile ``project``'s extensions in place using the zig environment.

    Orchestrates ``uv run --no-sync python setup.py build_ext --inplace``
    with the environment from :func:`compile_env` merged on top of the
    current environment.

    ``--no-sync`` matters here: without it, ``uv run`` implicitly syncs and
    builds the project itself first -- running its custom PEP 517 backend
    (``_zang_build.py``) in a throwaway build-isolation env -- which is a
    second, completely uncached compile through zig on every call (measured
    at ~4 minutes vs. ~3 seconds for the ``setup.py`` compile alone). The
    venv's actual dependencies are kept current by the explicit
    ``uv sync --no-install-project`` step in ``cli._scaffold_and_setup`` (and
    by ``zang add``/``zang remove``), so skipping ``uv run``'s own sync here
    is safe.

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
        no_sync=True,
    )
