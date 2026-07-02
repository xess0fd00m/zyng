"""Git repository C/C++ dependency management for zang.

Allows adding C/C++ libraries directly from git URLs, building them with the
zig toolchain, and exposing the compiled headers/libraries to setup.py via the
same ZANG_* environment variables as the Conan bridge.

pyproject.toml schema (array of tables under [tool.zang]):

    [[tool.zang.git_deps]]
    name = "zlib"
    url  = "https://github.com/madler/zlib"
    tag  = "v1.3.1"        # git tag (optional; takes precedence over ref)
    ref  = "main"          # branch or commit (optional)

``name`` is used as the local directory key under ``.zang/git/<name>/`` and
must be unique. It is also derived automatically from the URL basename when
omitted on the CLI.

Build strategy (tried in order for each dep):
    1. CMake  -- detected by the presence of ``CMakeLists.txt`` in the repo root.
       Configured with zig as CC/CXX/AR, ``BUILD_SHARED_LIBS=OFF``,
       ``CMAKE_POSITION_INDEPENDENT_CODE=ON``.
    2. Autotools -- detected by the presence of ``configure``, or
       ``configure.ac``/``configure.in`` (bootstrapped via ``autoreconf -fi``
       first). Configured with zig as CC/CXX/AR/RANLIB,
       ``--enable-static --disable-shared``.
    3. Header-only fallback -- neither of the above; the repo root (or its
       ``include/`` subdirectory) is added as an include path with no linking.

All artefacts (cloned sources + install trees) live under ``.zang/git/<name>/``.
``zang clean`` wipes ``.zang/`` entirely, which also clears these caches.
Re-running ``zang build`` afterwards will re-clone and re-build.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence

import tomlkit

from zang.project import Project

GIT_WORK_DIR = ".zang/git"
FLAGS_FILE = ".zang/git/flags.json"

ENV_VARS: Dict[str, str] = {
    "include_dirs": "ZANG_INCLUDE_DIRS",
    "library_dirs": "ZANG_LIBRARY_DIRS",
    "libraries": "ZANG_LIBRARIES",
}

_GIT_URL_RE = re.compile(
    r"^https?://"                           # http / https
    r"|^git://"                             # git protocol
    r"|^ssh://"                             # ssh protocol
    r"|^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:.+"  # git@host:path (SCP)
)


@dataclass
class GitDep:
    """A C/C++ dependency sourced from a git repository."""

    name: str
    url: str
    tag: Optional[str] = None
    ref: Optional[str] = None


@dataclass
class Flags:
    """Resolved compiler/linker inputs from built git dependencies."""

    include_dirs: List[str] = field(default_factory=list)
    library_dirs: List[str] = field(default_factory=list)
    libraries: List[str] = field(default_factory=list)


def is_valid_git_url(url: str) -> bool:
    """True when ``url`` looks like a git remote URL."""
    return bool(_GIT_URL_RE.match(url.strip()))


def name_from_url(url: str) -> str:
    """Derive a safe local name from a git URL.

    Examples::
        "https://github.com/madler/zlib.git"  -> "zlib"
        "git@github.com:user/my-lib"          -> "my-lib"
    """
    path = url.rstrip("/")
    if ":" in path and not path.startswith(("http", "git://", "ssh://")):
        path = path.split(":", 1)[-1]
    basename = path.split("/")[-1]
    name = re.sub(r"\.git$", "", basename)
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    return name or "dep"


# ---------------------------------------------------------------------------
# pyproject.toml read / write
# ---------------------------------------------------------------------------


def load_git_deps(project: Project) -> List[GitDep]:
    """Read ``[[tool.zang.git_deps]]`` entries from ``pyproject.toml``."""
    path = project.pyproject_path
    if not path.is_file():
        return []
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    try:
        entries = doc["tool"]["zang"]["git_deps"]
    except (KeyError, TypeError):
        return []
    deps: List[GitDep] = []
    for entry in entries or []:
        deps.append(
            GitDep(
                name=str(entry["name"]),
                url=str(entry["url"]),
                tag=str(entry["tag"]) if "tag" in entry else None,
                ref=str(entry["ref"]) if "ref" in entry else None,
            )
        )
    return deps


def add_git_dep(project: Project, dep: GitDep) -> None:
    """Append ``dep`` to ``[[tool.zang.git_deps]]`` in ``pyproject.toml``."""
    pyproject = project.pyproject_path
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))

    if "tool" not in doc:
        doc.add("tool", tomlkit.table(is_super_table=True))
    if "zang" not in doc["tool"]:
        doc["tool"].add("zang", tomlkit.table())
    zang = doc["tool"]["zang"]

    entry = tomlkit.table()
    entry.add("name", dep.name)
    entry.add("url", dep.url)
    if dep.tag:
        entry.add("tag", dep.tag)
    if dep.ref:
        entry.add("ref", dep.ref)

    if "git_deps" not in zang:
        aot = tomlkit.aot()
        aot.append(entry)
        zang.add("git_deps", aot)
    else:
        zang["git_deps"].append(entry)

    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")


def remove_git_dep(project: Project, name: str) -> bool:
    """Remove the git dep named ``name`` from ``pyproject.toml``.

    Also deletes its build artefacts from ``.zang/git/<name>/``.

    Returns:
        True if the dep was found and removed; False if not found.
    """
    pyproject = project.pyproject_path
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    try:
        zang = doc["tool"]["zang"]
        current = list(zang.get("git_deps") or [])
    except (KeyError, TypeError):
        return False

    to_keep = [e for e in current if str(e.get("name", "")) != name]
    if len(to_keep) == len(current):
        return False

    if to_keep:
        new_aot = tomlkit.aot()
        for e in to_keep:
            row = tomlkit.table()
            for k, v in e.items():
                row.add(k, v)
            new_aot.append(row)
        zang["git_deps"] = new_aot
    else:
        del zang["git_deps"]

    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")

    dep_dir = project.root / GIT_WORK_DIR / name
    if dep_dir.is_dir():
        shutil.rmtree(dep_dir)

    return True


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


def _run_cmd(
    argv: Sequence[str],
    cwd: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Run a bare subprocess (not via uv), raising RuntimeError on failure."""
    argv_str = [str(a) for a in argv]
    full_env = {**os.environ, **(env or {})}
    try:
        subprocess.run(
            argv_str,
            cwd=str(cwd) if cwd is not None else None,
            env=full_env,
            check=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Command not found: {argv_str[0]!r}. Is it installed and on PATH?"
        ) from exc


# ---------------------------------------------------------------------------
# Zig compiler wrappers (parallel to conan._zig_compiler_wrappers)
# ---------------------------------------------------------------------------


def _zig_compiler_wrappers(project: Project) -> Dict[str, str]:
    """Create zig compiler wrapper scripts in ``.zang/git/bin/``.

    Returns a mapping with keys ``c``, ``cpp``, ``ar``, ``ranlib`` pointing to
    the wrapper paths, matching the contract expected by cmake/autotools
    configure calls.
    """
    from zang import uvtool

    bindir = project.root / GIT_WORK_DIR / "bin"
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
        ("ranlib", "ranlib", "zig-ranlib"),
    ):
        p = bindir / fname
        p.write_text(
            f'#!/bin/sh\nexec "{python}" -m ziglang {subcmd} "$@"\n',
            encoding="utf-8",
        )
        p.chmod(0o755)
        wrappers[key] = str(p)
    return wrappers


# ---------------------------------------------------------------------------
# Clone / build helpers
# ---------------------------------------------------------------------------


def _clone_or_update(src_dir: Path, dep: GitDep) -> None:
    """Clone the repo if missing; fetch and checkout the requested revision."""
    if not (src_dir / ".git").exists():
        src_dir.mkdir(parents=True, exist_ok=True)
        _run_cmd(["git", "clone", dep.url, str(src_dir)])
    else:
        _run_cmd(["git", "fetch", "--tags", "--prune"], cwd=src_dir)

    checkout = dep.tag or dep.ref
    if checkout:
        _run_cmd(["git", "checkout", checkout], cwd=src_dir)


def _build_cmake(
    src_dir: Path,
    install_dir: Path,
    wrappers: Dict[str, str],
) -> bool:
    """Configure, build and install a CMake project using zig.

    Returns False if no ``CMakeLists.txt`` is present (caller tries fallback).
    Raises RuntimeError if cmake is missing or the build fails.
    """
    if not (src_dir / "CMakeLists.txt").exists():
        return False
    if not shutil.which("cmake"):
        raise RuntimeError(
            "cmake is required to build this git dependency but was not found on "
            "PATH. Install cmake and retry."
        )
    build_dir = src_dir / "_zang_build"
    build_dir.mkdir(exist_ok=True)
    _run_cmd(
        [
            "cmake",
            "-S", str(src_dir),
            "-B", str(build_dir),
            f"-DCMAKE_C_COMPILER={wrappers['c']}",
            f"-DCMAKE_CXX_COMPILER={wrappers['cpp']}",
            f"-DCMAKE_AR={wrappers['ar']}",
            f"-DCMAKE_INSTALL_PREFIX={install_dir}",
            "-DCMAKE_BUILD_TYPE=Release",
            "-DBUILD_SHARED_LIBS=OFF",
            "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
        ]
    )
    _run_cmd(
        ["cmake", "--build", str(build_dir), "--parallel", str(os.cpu_count() or 1)]
    )
    _run_cmd(["cmake", "--install", str(build_dir)])
    return True


def _build_autotools(
    src_dir: Path,
    install_dir: Path,
    wrappers: Dict[str, str],
) -> bool:
    """Configure, build and install a GNU Autotools project using zig.

    Returns False if neither a ``configure`` script nor a ``configure.ac``/
    ``configure.in`` source is present (caller tries the header-only
    fallback). Raises RuntimeError if required tools are missing or the
    build fails.
    """
    configure = src_dir / "configure"
    has_configure_source = any(
        (src_dir / name).exists() for name in ("configure.ac", "configure.in")
    )
    if not configure.exists() and not has_configure_source:
        return False

    if not configure.exists():
        if not shutil.which("autoreconf"):
            raise RuntimeError(
                "autoreconf is required to bootstrap this git dependency's "
                "configure script but was not found on PATH. Install "
                "autoconf, automake, and libtool and retry."
            )
        _run_cmd(["autoreconf", "-fi"], cwd=src_dir)

    if not shutil.which("make"):
        raise RuntimeError(
            "make is required to build this git dependency but was not found "
            "on PATH. Install make and retry."
        )

    env = {
        "CC": wrappers["c"],
        "CXX": wrappers["cpp"],
        "AR": wrappers["ar"],
        "RANLIB": wrappers["ranlib"],
    }
    _run_cmd(
        [
            str(configure),
            f"--prefix={install_dir}",
            "--enable-static",
            "--disable-shared",
        ],
        cwd=src_dir,
        env=env,
    )
    _run_cmd(["make", f"-j{os.cpu_count() or 1}"], cwd=src_dir, env=env)
    _run_cmd(["make", "install"], cwd=src_dir, env=env)
    return True


def _collect_install_flags(install_dir: Path, flags: Flags) -> None:
    """Pull include/lib dirs and static library names from a cmake install tree."""
    include_dir = install_dir / "include"
    if include_dir.is_dir() and str(include_dir) not in flags.include_dirs:
        flags.include_dirs.append(str(include_dir))

    for subdir in ("lib", "lib64", "lib32"):
        lib_dir = install_dir / subdir
        if not lib_dir.is_dir():
            continue
        static_libs = list(lib_dir.glob("lib*.a"))
        if not static_libs:
            continue
        if str(lib_dir) not in flags.library_dirs:
            flags.library_dirs.append(str(lib_dir))
        for lib_file in static_libs:
            libname = lib_file.stem[3:]  # strip "lib" prefix
            if libname and libname not in flags.libraries:
                flags.libraries.append(libname)


def _collect_header_only_flags(src_dir: Path, flags: Flags) -> None:
    """Add the repo's ``include/`` dir (or root) as a header search path."""
    include_dir = src_dir / "include"
    target = str(include_dir) if include_dir.is_dir() else str(src_dir)
    if target not in flags.include_dirs:
        flags.include_dirs.append(target)


# ---------------------------------------------------------------------------
# Public install / load / env API
# ---------------------------------------------------------------------------


def install(project: Project) -> Flags:
    """Clone, build, and resolve all ``[[tool.zang.git_deps]]`` dependencies.

    Idempotent: skips deps whose install directory already exists and is
    non-empty (re-run ``zang clean`` to force a full rebuild).

    Returns:
        The combined :class:`Flags` for all git deps.

    Raises:
        RuntimeError: If ``git`` is not on PATH, or a cmake/autotools build fails.
        subprocess.CalledProcessError: If a subprocess exits non-zero.
    """
    deps = load_git_deps(project)
    if not deps:
        return Flags()

    if not shutil.which("git"):
        raise RuntimeError(
            "git is required for git dependencies but was not found on PATH."
        )

    wrappers = _zig_compiler_wrappers(project)
    flags = Flags()

    for dep in deps:
        work_dir = project.root / GIT_WORK_DIR / dep.name
        src_dir = work_dir / "src"
        install_dir = work_dir / "install"

        # Idempotent: already built.
        if install_dir.is_dir() and any(install_dir.iterdir()):
            _collect_install_flags(install_dir, flags)
            continue

        _clone_or_update(src_dir, dep)

        built = _build_cmake(src_dir, install_dir, wrappers)
        if not built:
            built = _build_autotools(src_dir, install_dir, wrappers)
        if built:
            _collect_install_flags(install_dir, flags)
        else:
            _collect_header_only_flags(src_dir, flags)

    _write_flags(project, flags)
    return flags


def load_flags(project: Project) -> Flags:
    """Load previously resolved flags from ``.zang/git/flags.json``.

    Returns an empty :class:`Flags` if the cache file does not exist.
    """
    path = project.root / FLAGS_FILE
    if not path.is_file():
        return Flags()
    data = json.loads(path.read_text(encoding="utf-8"))
    return Flags(
        include_dirs=list(data.get("include_dirs", [])),
        library_dirs=list(data.get("library_dirs", [])),
        libraries=list(data.get("libraries", [])),
    )


def _write_flags(project: Project, flags: Flags) -> None:
    path = project.root / FLAGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(flags), indent=2) + "\n", encoding="utf-8")


def flags_to_env(flags: Flags) -> Dict[str, str]:
    """Convert :class:`Flags` into the ``ZANG_*`` env vars (os.pathsep-joined)."""
    return {
        ENV_VARS["include_dirs"]: os.pathsep.join(flags.include_dirs),
        ENV_VARS["library_dirs"]: os.pathsep.join(flags.library_dirs),
        ENV_VARS["libraries"]: os.pathsep.join(flags.libraries),
    }
