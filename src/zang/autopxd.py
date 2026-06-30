"""Optional autopxd2 integration — generate .pxd declarations from C headers.

When ``autopxd`` is on PATH, :func:`generate` is called after a successful
``zang add-c`` to spare the user from writing ``cdef extern from`` boilerplate.
The tool is a soft dependency: its absence is a silent no-op.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

from zang.project import Project


def is_available() -> bool:
    """True when the ``autopxd`` executable is on PATH."""
    return shutil.which("autopxd") is not None


def _lib_name(conan_ref: str) -> str:
    """Extract the package name from a Conan reference (``name/version``)."""
    return conan_ref.split("/")[0]


def _find_header(lib_name: str, include_dirs: List[str]) -> Optional[Path]:
    """Locate the primary C header for ``lib_name`` inside ``include_dirs``.

    Strategy (in order):
    1. ``<include_dir>/<lib_name>.h``  — the conventional single-header layout.
    2. If exactly one ``.h`` file exists across all include dirs, use it.

    Returns None when the header is ambiguous or absent.
    """
    for d in include_dirs:
        candidate = Path(d) / f"{lib_name}.h"
        if candidate.is_file():
            return candidate

    all_headers: List[Path] = []
    for d in include_dirs:
        all_headers.extend(Path(d).glob("*.h"))
    if len(all_headers) == 1:
        return all_headers[0]

    return None


def generate(
    project: Project,
    lib_name: str,
    include_dirs: List[str],
) -> Optional[Path]:
    """Run ``autopxd`` on the primary header and write ``<lib_name>.pxd``.

    Output goes to ``src/<package>/<lib_name>.pxd`` alongside the ``.pyx``
    sources. Returns the written path, or None if autopxd is unavailable,
    the header cannot be identified, or autopxd exits non-zero.

    Args:
        project: The active zang project.
        lib_name: Bare library name (e.g. ``"zlib"``).
        include_dirs: Resolved include directories from Conan flags.

    Returns:
        The path of the written ``.pxd`` file, or None.
    """
    header = _find_header(lib_name, include_dirs)
    if header is None:
        return None

    result = subprocess.run(
        ["autopxd", str(header)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None

    out = project.src_dir / f"{lib_name}.pxd"
    out.write_text(result.stdout, encoding="utf-8")
    return out
