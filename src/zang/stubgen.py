"""Generate a Cython ``.pxd`` from a vendored C dependency's headers.

Backs ``zang gen-stubs`` (and ``zang add-c``'s automatic post-install call):
turns ``include/<name>/<header>.h`` into ``include/<name>/<name>.pxd`` so a
project's own ``.pyx`` files can ``cimport <name>`` right away instead of
hand-transcribing declarations.

Uses the ``autopxd2`` CLI (PyPI package ``autopxd2``, console script
``autopxd``) -- a purpose-built C-header-to-``.pxd`` tool, rather than
hand-rolling a C parser. ``autopxd2`` is a hard dependency of zang itself
(like ``conan`` for the ``add-c --conan`` backend), so it's always installed
and on PATH alongside zang -- no separate ``uv tool install`` step.

Output deliberately lives at ``include/<name>/<name>.pxd``, next to the
dependency's vendored headers, rather than under ``src/<package>/`` --
verified empirically that this needs a matching ``setup.py.j2`` change
(``cythonize(..., include_path=include_dirs)``): ``Extension.include_dirs``
only reaches the C *compiler's* own ``-I`` flags, not Cython's separate
``cimport``/``.pxd`` search path, which otherwise only checks the ``.pyx``'s
own directory. Without that fix a generated ``.pxd`` here would silently
never resolve.

No ``.pyi`` is generated here (see issue #39's open design fork): a
``cdef extern from`` declaration isn't Python-callable at all without a
hand-written ``def``/``cpdef`` wrapper in the user's own ``.pyx``, whose
signature zang has no way to predict -- a ``.pyi`` for the raw header would
describe an API that doesn't exist at the Python layer. The existing
hand-authored ``.pyi`` convention (see ARCHITECTURE.md) still applies to
whatever wrapper module the user writes on top of the generated ``.pxd``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional, Sequence

from zang import toolexe

AUTOPXD = toolexe.resolve("autopxd")


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess:
    """Run an autopxd2 subprocess -- the single choke point for this module's shell-outs.

    ``stderr`` is inherited (not captured) so autopxd2's own warnings --
    notably its "libclang not available, falling back to pycparser (legacy)"
    notice -- reach the user directly rather than being silently swallowed;
    that fallback can produce lower-fidelity types for headers with complex
    transitively-included system headers (verified: pycparser backend
    collapses fixed-width/`size_t` typedefs pulled in from `<stdint.h>` to
    plain `ctypedef int` for a header that includes it), so it matters that
    the user sees the warning.
    """
    argv = [str(a) for a in argv]
    try:
        return subprocess.run(argv, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"could not run autopxd2 ({argv[0]!r}). zang depends on autopxd2 and "
            "installs it automatically -- if it's still missing, your zang install "
            "may be broken (e.g. installed without its dependencies); reinstall with "
            "'uv tool install --force zang'."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"'{' '.join(argv)}' failed (exit {exc.returncode}); see autopxd2's output above."
        ) from exc


def default_header(include_dir: Path, name: str) -> Path:
    """Pick which header to feed autopxd2 when none is given explicitly.

    Args:
        include_dir: A dependency's vendored include directory.
        name: The dependency's name.

    Returns:
        ``<name>.h`` if it exists directly under ``include_dir`` (the common
        convention -- e.g. zlib's own ``zlib.h``); otherwise the sole
        top-level ``.h`` file, if there is exactly one.

    Raises:
        RuntimeError: If there's no top-level ``.h`` file, or more than one
            and none matches ``<name>.h`` -- the caller must disambiguate.
    """
    candidate = include_dir / f"{name}.h"
    if candidate.is_file():
        return candidate

    headers = sorted(p for p in include_dir.glob("*.h") if p.is_file())
    if len(headers) == 1:
        return headers[0]
    if not headers:
        raise RuntimeError(f"no .h files found directly under {include_dir}")
    raise RuntimeError(
        f"multiple headers found under {include_dir} and none named '{name}.h'; "
        "pass --header to pick one: " + ", ".join(h.name for h in headers)
    )


def generate(include_dir: Path, name: str, header: Optional[Path] = None) -> Path:
    """Generate ``<name>.pxd`` in ``include_dir`` from a header.

    Args:
        include_dir: The dependency's vendored include directory
            (``include/<name>``); also where the ``.pxd`` is written, so it
            shares the directory already on the project's Cython
            ``include_path`` for this dependency.
        name: Dependency name -- also the ``.pxd``'s module name, so
            ``cimport <name>`` in a project ``.pyx`` resolves to it.
        header: Path to the header to parse. Defaults to
            :func:`default_header`'s pick.

    Returns:
        Path to the generated ``.pxd`` file.

    Raises:
        RuntimeError: If autopxd2 isn't installed, the header can't be
            resolved unambiguously, or generation fails.
    """
    header_path = header if header is not None else default_header(include_dir, name)
    output = include_dir / f"{name}.pxd"
    _run([AUTOPXD, "-I", str(include_dir), str(header_path), str(output)])
    return output
