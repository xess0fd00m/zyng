"""Optional autopxd2 integration — generate .pxd declarations from C headers.

When ``autopxd`` is on PATH, :func:`generate` is called after a successful
``zang add-c`` to spare the user from writing ``cdef extern from`` boilerplate.
The tool is a soft dependency: its absence is a silent no-op.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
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
    1. ``<include_dir>/<lib_name>.h``         — single-header layout.
    2. ``<include_dir>/<lib_name>/<lib_name>.h`` — project-in-subdir layout.
    3. A file named ``<lib_name>.h`` (case-insensitive) anywhere under an
       include dir — covers installs like ``include/cjson/cJSON.h`` where the
       install dir casing doesn't match the library name.
    4. If exactly one ``.h`` file exists anywhere under the include dirs, use it.

    Returns None when the header is ambiguous or absent.
    """
    for d in include_dirs:
        candidate = Path(d) / f"{lib_name}.h"
        if candidate.is_file():
            return candidate

    for d in include_dirs:
        candidate = Path(d) / lib_name / f"{lib_name}.h"
        if candidate.is_file():
            return candidate

    lower = lib_name.lower()
    for d in include_dirs:
        for header in sorted(Path(d).rglob("*.h")):
            if header.stem.lower() == lower:
                return header

    all_headers: List[Path] = []
    for d in include_dirs:
        all_headers.extend(Path(d).rglob("*.h"))
    if len(all_headers) == 1:
        return all_headers[0]

    return None


class AutopxdError(Exception):
    """Raised when autopxd finds the header but exits non-zero."""

    def __init__(self, header: Path, stderr: str) -> None:
        self.header = header
        self.stderr = stderr
        super().__init__(f"autopxd failed on {header}: {stderr[:200]}")


def generate(
    project: Project,
    lib_name: str,
    include_dirs: List[str],
) -> Optional[Path]:
    """Run ``autopxd`` on the primary header and write ``<lib_name>.pxd``.

    Output goes to ``src/<package>/<lib_name>.pxd`` alongside the ``.pyx``
    sources. Returns the written path, or None if the header cannot be
    identified. Raises :exc:`AutopxdError` when autopxd is found but exits
    non-zero (so callers can show a targeted message rather than "header not
    found").

    Args:
        project: The active zang project.
        lib_name: Bare library name (e.g. ``"zlib"``).
        include_dirs: Resolved include directories from Conan flags.

    Returns:
        The path of the written ``.pxd`` file, or None when header is absent.

    Raises:
        AutopxdError: autopxd found the header but failed to process it.
    """
    header = _find_header(lib_name, include_dirs)
    if header is None:
        return None

    # autopxd2 opens headers as UTF-8; work around Latin-1 encoded headers
    # (e.g. author names with umlauts) by writing a UTF-8 temp copy.
    raw = header.read_bytes()
    temp_path: Optional[Path] = None
    try:
        raw.decode("utf-8")
        working = header
    except UnicodeDecodeError:
        tmp = tempfile.NamedTemporaryFile(
            suffix=".h",
            delete=False,
            mode="w",
            encoding="utf-8",
            dir=header.parent,
            prefix="_zang_",
        )
        tmp.write(raw.decode("latin-1"))
        tmp.close()
        working = temp_path = Path(tmp.name)

    try:
        argv = ["autopxd", str(working)]
        for d in include_dirs:
            argv += ["-I", d]

        result = subprocess.run(argv, capture_output=True, text=True)
        if result.returncode != 0:
            raise AutopxdError(header, result.stderr)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)

    pxd_text = result.stdout
    if temp_path is not None:
        pxd_text = pxd_text.replace(str(temp_path), str(header))

    out = project.src_dir / f"{lib_name}.pxd"
    out.write_text(pxd_text, encoding="utf-8")
    return out
