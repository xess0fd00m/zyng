"""Conan 2.x integration (opt-in C/C++ dependency management).

Conan is a *per-project dev dependency*, never a global tool. The first time a
project needs it, :func:`ensure_conan` bootstraps it via ``uv add --dev conan``
and runs ``conan profile detect``.

The bridge to the build is the :class:`Flags` triple. :func:`install` runs a
JSON-formatted ``conan install``, parses ``cpp_info`` out of the dependency
graph, and writes ``.zang/conan/flags.json``. ``cli.build`` loads those flags
and exports them to ``setup.py`` as the ``ZANG_*`` environment variables:

    include_dirs -> ZANG_INCLUDE_DIRS
    library_dirs -> ZANG_LIBRARY_DIRS
    libraries    -> ZANG_LIBRARIES

each os.pathsep-joined.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Sequence

from zang import uvtool
from zang.project import Project

#: Conan working directory relative to the project root.
CONAN_OUTPUT_FOLDER = ".zang/conan"
#: Cached parsed-flags artefact.
FLAGS_FILE = ".zang/conan/flags.json"

#: Mapping from :class:`Flags` fields to the env vars setup.py consumes.
ENV_VARS = {
    "include_dirs": "ZANG_INCLUDE_DIRS",
    "library_dirs": "ZANG_LIBRARY_DIRS",
    "libraries": "ZANG_LIBRARIES",
}


@dataclass
class Flags:
    """Resolved C/C++ compiler/linker inputs from Conan's ``cpp_info``.

    Attributes:
        include_dirs: Header search paths (``-I``).
        library_dirs: Library search paths (``-L``).
        libraries: Library names to link (``-l``), without prefix/suffix.
    """

    include_dirs: List[str] = field(default_factory=list)
    library_dirs: List[str] = field(default_factory=list)
    libraries: List[str] = field(default_factory=list)


def _conanfile_path(project: Project) -> Path:
    """Absolute path to the project's ``conanfile.txt``."""
    return project.root / "conanfile.txt"


def conanfile_path(project: Project) -> Path:
    """Public accessor for the project's ``conanfile.txt`` path."""
    return _conanfile_path(project)


#: A Conan recipe reference: ``name/version`` with an optional ``@user/channel``.
_REFERENCE_RE = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*/[^@/\s]+(?:@[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?$"
)


def is_valid_reference(ref: str) -> bool:
    """True when ``ref`` looks like a Conan reference (``name/version[@user/channel]``).

    Conan requires an explicit version; a bare name like ``zlib`` is rejected so
    we fail fast with a helpful message instead of corrupting ``conanfile.txt``.
    """
    return bool(_REFERENCE_RE.match(ref.strip()))


def _read_requires(path: Path) -> List[str]:
    """Return the ``[requires]`` entries from a ``conanfile.txt`` (or [])."""
    if not path.is_file():
        return []
    requires: List[str] = []
    in_section = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_section = line.lower() == "[requires]"
            continue
        if in_section and line and not line.startswith("#"):
            requires.append(line)
    return requires


def _write_requires(path: Path, requires: Sequence[str]) -> None:
    """Rewrite the ``[requires]`` section of ``conanfile.txt`` in place.

    Other sections of the file are preserved verbatim.
    """
    lines = (
        path.read_text(encoding="utf-8").splitlines()
        if path.is_file()
        else ["[requires]", "", "[generators]"]
    )
    out: List[str] = []
    i = 0
    n = len(lines)
    replaced = False
    while i < n:
        stripped = lines[i].strip()
        if stripped.lower() == "[requires]":
            out.append(lines[i])
            for req in requires:
                out.append(req)
            replaced = True
            i += 1
            # skip the old body of [requires] up to the next section
            while i < n and not (
                lines[i].strip().startswith("[") and lines[i].strip().endswith("]")
            ):
                i += 1
        else:
            out.append(lines[i])
            i += 1
    if not replaced:
        section = ["[requires]", *requires, ""]
        out = section + out
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def ensure_conan(project: Project) -> None:
    """Ensure Conan is available for ``project`` (bootstrap on first use).

    Adds ``conan`` to the project's dev group via uv if absent and runs
    ``conan profile detect`` (idempotent) so a default profile exists.
    """
    if not _has_conan(project):
        uvtool.add(project.root, ["conan"], dev=True)
    # Create a default profile if one does not already exist (idempotent).
    uvtool.run(
        project.root,
        ["conan", "profile", "detect", "--exist-ok"],
    )


def _has_conan(project: Project) -> bool:
    """Best-effort check whether conan is already a project dev dependency."""
    pyproject = project.pyproject_path
    if not pyproject.is_file():
        return False
    return "conan" in pyproject.read_text(encoding="utf-8")


def add_requires(project: Project, libs: Sequence[str]) -> None:
    """Add ``libs`` (Conan references) to the project's ``conanfile.txt``.

    Raises:
        ValueError: If any reference is not a valid ``name/version`` form; the
            file is left untouched in that case (validated before any write).
    """
    invalid = [lib for lib in libs if not is_valid_reference(lib)]
    if invalid:
        raise ValueError(
            "invalid Conan reference(s): "
            + ", ".join(invalid)
            + ". Use the form name/version[@user/channel], e.g. zlib/1.3.1."
        )
    path = _conanfile_path(project)
    current = _read_requires(path)
    for lib in libs:
        if lib not in current:
            current.append(lib)
    _write_requires(path, current)


def remove_requires(project: Project, libs: Sequence[str]) -> None:
    """Remove ``libs`` (Conan references) from the project's ``conanfile.txt``."""
    path = _conanfile_path(project)
    drop = set(libs)
    current = [r for r in _read_requires(path) if r not in drop]
    _write_requires(path, current)


def _is_usable_dir(value: str) -> bool:
    """True only for absolute paths that exist (drops bare 'include'/'lib')."""
    return bool(value) and os.path.isabs(value) and os.path.isdir(value)


def _collect_cpp_info(node: Any, flags: Flags) -> None:
    """Recursively pull include/lib dirs and libs out of a conan graph node."""
    if isinstance(node, dict):
        for key in ("includedirs", "include_dirs"):
            for value in node.get(key) or []:
                if _is_usable_dir(value) and value not in flags.include_dirs:
                    flags.include_dirs.append(value)
        for key in ("libdirs", "library_dirs"):
            for value in node.get(key) or []:
                if _is_usable_dir(value) and value not in flags.library_dirs:
                    flags.library_dirs.append(value)
        for key in ("libs", "system_libs", "libraries"):
            for value in node.get(key) or []:
                if value and value not in flags.libraries:
                    flags.libraries.append(value)


def _parse_graph(data: Dict[str, Any]) -> Flags:
    """Parse a ``conan install --format=json`` graph into :class:`Flags`."""
    flags = Flags()
    nodes = (
        data.get("graph", {}).get("nodes", {})
        if isinstance(data.get("graph"), dict)
        else {}
    )
    # nodes may be a dict keyed by id or a list
    iter_nodes = nodes.values() if isinstance(nodes, dict) else (nodes or [])
    for node in iter_nodes:
        if not isinstance(node, dict):
            continue
        cpp_info = node.get("cpp_info")
        if isinstance(cpp_info, dict):
            # cpp_info is keyed by component name (often "root")
            for component in cpp_info.values():
                _collect_cpp_info(component, flags)
    return flags


def _zig_compiler_wrappers(project: Project) -> Dict[str, str]:
    """Create shell wrappers so Conan compiles C/C++ deps with zig, not gcc.

    Conan builds missing dependencies from source using its profile's
    compiler. To keep the whole toolchain hermetic, we generate tiny wrapper
    scripts that exec ``<venv-python> -m ziglang cc|c++|ar`` and point Conan at
    them. The venv interpreter path is baked in so the wrappers don't depend on
    PATH inside Conan's nested build processes.

    Returns:
        Mapping with absolute wrapper paths under keys ``c``, ``cpp``, ``ar``.
    """
    bindir = project.root / CONAN_OUTPUT_FOLDER / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    proc = uvtool.run(
        project.root,
        ["python", "-c", "import sys; print(sys.executable)"],
        capture=True,
    )
    python = (getattr(proc, "stdout", "") or "").strip() or "python"
    wrappers: Dict[str, str] = {}
    for key, subcmd, fname in (
        ("c", "cc", "zig-cc"),
        ("cpp", "c++", "zig-c++"),
        ("ar", "ar", "zig-ar"),
    ):
        path = bindir / fname
        path.write_text(
            f'#!/bin/sh\nexec "{python}" -m ziglang {subcmd} "$@"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)
        wrappers[key] = str(path)
    return wrappers


def install(project: Project) -> Flags:
    """Resolve C/C++ deps (built with zig) and cache the compiler flags.

    Runs ``conan install . --output-folder=.zang/conan --build=missing
    --format=json`` (inside the project venv) with Conan's compiler pointed at
    zig wrappers, parses the resulting graph's ``cpp_info`` into a
    :class:`Flags`, writes it to ``.zang/conan/flags.json``, and returns it.

    Args:
        project: The project to resolve dependencies for.

    Returns:
        The parsed :class:`Flags`.

    Raises:
        subprocess.CalledProcessError: If the conan install fails.
    """
    ensure_conan(project)
    output_folder = project.root / CONAN_OUTPUT_FOLDER
    output_folder.mkdir(parents=True, exist_ok=True)
    json_path = output_folder / "graph.json"

    wrappers = _zig_compiler_wrappers(project)
    # CMake recipes honour the compiler_executables conf; Autotools/Make recipes
    # honour the CC/CXX/AR env. Set both so deps build with zig either way.
    compiler_conf = (
        "tools.build:compiler_executables="
        "{{'c': '{c}', 'cpp': '{cpp}'}}".format(**wrappers)
    )
    conan_env = {"CC": wrappers["c"], "CXX": wrappers["cpp"], "AR": wrappers["ar"]}

    proc = uvtool.run(
        project.root,
        [
            "conan",
            "install",
            ".",
            f"--output-folder={CONAN_OUTPUT_FOLDER}",
            "--build=missing",
            "-c",
            compiler_conf,
            "--format=json",
        ],
        env=conan_env,
        capture=True,
    )
    # With --format=json, conan emits the graph on stdout (progress goes to
    # stderr, which stays visible).
    data: Dict[str, Any] = {}
    if getattr(proc, "stdout", None):
        try:
            data = json.loads(proc.stdout)
        except (json.JSONDecodeError, TypeError):
            data = {}
    if not data and json_path.is_file():
        data = json.loads(json_path.read_text(encoding="utf-8"))

    flags = _parse_graph(data) if data else Flags()
    _write_flags(project, flags)
    return flags


def _flags_file(project: Project) -> Path:
    """Absolute path to the cached ``flags.json``."""
    return project.root / FLAGS_FILE


def _write_flags(project: Project, flags: Flags) -> None:
    """Persist ``flags`` to ``.zang/conan/flags.json``."""
    path = _flags_file(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(flags), indent=2) + "\n", encoding="utf-8")


def load_flags(project: Project) -> Flags:
    """Load previously resolved flags from ``.zang/conan/flags.json``.

    Returns an empty :class:`Flags` if the cache file does not exist.
    """
    path = _flags_file(project)
    if not path.is_file():
        return Flags()
    data = json.loads(path.read_text(encoding="utf-8"))
    return Flags(
        include_dirs=list(data.get("include_dirs", [])),
        library_dirs=list(data.get("library_dirs", [])),
        libraries=list(data.get("libraries", [])),
    )


def flags_to_env(flags: Flags) -> Dict[str, str]:
    """Convert :class:`Flags` into the ``ZANG_*`` env vars (os.pathsep-joined)."""
    return {
        ENV_VARS["include_dirs"]: os.pathsep.join(flags.include_dirs),
        ENV_VARS["library_dirs"]: os.pathsep.join(flags.library_dirs),
        ENV_VARS["libraries"]: os.pathsep.join(flags.libraries),
    }
