"""Thin wrapper around the ``conan`` CLI (Conan 2.x).

Mirrors ``uvtool.py``'s single-choke-point pattern: every ``conan`` subprocess
invocation funnels through :func:`_run` so tests can stub it without spawning
real processes.
"""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

from zyng import gitdep, toolexe
from zyng.project import Project

CONAN = toolexe.resolve("conan")

#: The clang inside current zig releases, as Conan's ``compiler.version``.
CLANG_VERSION = "22"


def _run(argv: Sequence[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Run a conan subprocess -- the single choke point for all conan shell-outs.

    ``stdout`` is captured as text (callers parse ``--format=json`` output from
    it); ``stderr`` is left inherited so conan's human-readable build/download
    progress stays visible for potentially slow ``--build=missing`` installs.
    """
    argv = [str(a) for a in argv]
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"could not run conan ({argv[0]!r}). zyng depends on Conan (https://conan.io) "
            "and installs it automatically -- if it's still missing, your zyng install "
            "may be broken (e.g. installed without its dependencies); reinstall with "
            "'uv tool install --force zyng'."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"'{' '.join(argv)}' failed (exit {exc.returncode}); see conan's output above."
        ) from exc


def _ensure_default_profile() -> None:
    """Auto-create Conan's default profile if this is a fresh Conan install.

    A brand-new ``CONAN_HOME`` has no profiles at all, so ``conan install``
    fails outright with "the default build profile ... doesn't exist" before
    it gets anywhere near resolving the requested package -- detection
    (compiler/arch/etc.) is a one-time machine-specific step Conan expects
    users to run by hand (``conan profile detect``), which zyng shouldn't
    force people to discover from a raw Conan traceback.

    Checked via ``conan profile list`` rather than calling ``conan profile
    detect`` unconditionally: re-running detect over an *existing* default
    profile is itself a Conan error (it refuses to overwrite without
    ``--force``), so this must stay a no-op once a profile exists.
    """
    result = _run([CONAN, "profile", "list", "--format=json"])
    if "default" not in json.loads(result.stdout):
        _run([CONAN, "profile", "detect"])


def _write_zig_profiles(project: Project, work_dir: Path) -> Tuple[Path, Path]:
    """Write the (host, build) Conan profiles that build packages with zig and libc++.

    The binaries on ConanCenter are built with gcc and libstdc++, whose C++
    symbols never match zig's libc++: the extension links, then fails to
    import. On Windows they are MSVC's, which zig cannot link at all. No binary there matches this profile, so ``--build=missing``
    compiles the package (and its dependencies) with zig, for the same target
    as the extension.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    wrappers = gitdep.write_zig_wrappers(
        project,
        work_dir / "wrappers",
        {"cc": "cc", "cxx": "c++", "ar": "ar", "ranlib": "ranlib"},
        target=project.zig_target(),
    )
    windows = sys.platform == "win32"
    machine = platform.machine().lower()
    arch = {"aarch64": "armv8", "arm64": "armv8", "amd64": "x86_64"}.get(machine, machine)
    compilers = json.dumps({"c": str(wrappers["cc"]), "cpp": str(wrappers["cxx"])})
    lines = [
        "[settings]",
        f"os={'Windows' if windows else 'Linux'}",
        f"arch={arch}",
        "build_type=Release",
        "compiler=clang",
        f"compiler.version={CLANG_VERSION}",
        "compiler.libcxx=libc++",
        "compiler.cppstd=17",
        "[options]",
        "*:shared=False",
        *([] if windows else ["*:fPIC=True"]),
        "[conf]",
        f"tools.build:compiler_executables={compilers}",
        "[buildenv]",
        f"CC={wrappers['cc']}",
        f"CXX={wrappers['cxx']}",
        f"AR={wrappers['ar']}",
        f"RANLIB={wrappers['ranlib']}",
    ]
    host, build = work_dir / "zig-host.profile", work_dir / "zig-build.profile"
    build.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if windows or shutil.which("cmake") is None:
        # Most recipes need CMake; ConanCenter has prebuilt ones. On Windows
        # its default generator would look for Visual Studio.
        lines.insert(lines.index("[buildenv]"), "tools.cmake.cmaketoolchain:generator=Ninja")
        lines += ["[tool_requires]", "cmake/[>=3.25 <4]", "ninja/[>=1.11]"]
    host.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return host, build


def _merge_dirs(sources: Sequence[str], dest: Path) -> Optional[Path]:
    """Copy the existing directories in ``sources`` into ``dest``; None if there are none."""
    for source in sources:
        if Path(source).is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True)
    return dest if dest.is_dir() else None


class ConanPackage(NamedTuple):
    """Resolved include/lib output of a ``conan install`` for one package.

    Attributes:
        include: Directory with the headers of the package and of everything
            it depends on, or None if there are none.
        lib: Same for the libraries, or None (e.g. a header-only package).
        libraries: Linker names of all those libraries, dependents first,
            e.g. ``["z"]`` for zlib.
    """

    include: Optional[Path]
    lib: Optional[Path]
    libraries: List[str]


def install(
    project: Project, ref: str, options: Sequence[str], deploy_dir: Path
) -> ConanPackage:
    """Install ``ref`` and its dependencies via Conan into ``deploy_dir``.

    On Linux and Windows packages are built with zig (see :func:`_write_zig_profiles`);
    elsewhere Conan's default profile is used.

    The headers, libraries and linker names come from the ``cpp_info`` in
    ``conan install --format=json``; the ``full_deploy`` deployer makes those
    paths point into ``deploy_dir``.

    Args:
        project: The project the package is for.
        ref: Conan package reference, e.g. ``"fmt/10.2.1"``.
        options: Package options, e.g. ``["shared=False"]``, passed as
            ``-o <name>/*:<option>``.
        deploy_dir: Directory ``conan install`` deploys into.

    Raises:
        RuntimeError: If conan isn't installed, the install fails, or its
            output doesn't contain the requested package.
    """
    name = ref.split("/")[0]
    argv: List[str] = [
        CONAN,
        "install",
        f"--requires={ref}",
        f"-of={deploy_dir}",
        "--deployer=full_deploy",
        "--build=missing",
        "--format=json",
    ]
    if sys.platform in ("linux", "win32"):
        host, build = _write_zig_profiles(project, deploy_dir)
        argv += [f"-pr:h={host}", f"-pr:b={build}"]
    else:
        _ensure_default_profile()
        if sys.platform == "darwin":
            argv += ["-s:h", f"os.version={(project.zig_target() or '').rpartition('-macos.')[2]}"]
    for option in options:
        argv += ["-o", f"{name}/*:{option}"]

    result = _run(argv)
    try:
        nodes = json.loads(result.stdout)["graph"]["nodes"].values()
    except (json.JSONDecodeError, KeyError) as exc:
        raise RuntimeError(
            f"could not parse 'conan install --requires={ref}' JSON output"
        ) from exc

    if not any(n.get("name") == name for n in nodes):
        raise RuntimeError(
            f"'conan install --requires={ref}' did not report a package named "
            f"{name!r} in its dependency graph"
        )

    include_dirs: List[str] = []
    lib_dirs: List[str] = []
    libraries: List[str] = []
    system_libraries: List[str] = []
    for node in nodes:
        # Build-context nodes are tools (cmake, ...), not something to link.
        if node.get("context", "host") != "host":
            continue
        # Packages such as fmt list their libs on components, not on "root".
        for component in (node.get("cpp_info") or {}).values():
            component = component or {}
            include_dirs += component.get("includedirs") or []
            lib_dirs += component.get("libdirs") or []
            libraries += component.get("libs") or []
            system_libraries += component.get("system_libs") or []

    return ConanPackage(
        include=_merge_dirs(list(dict.fromkeys(include_dirs)), deploy_dir / "merged" / "include"),
        lib=_merge_dirs(list(dict.fromkeys(lib_dirs)), deploy_dir / "merged" / "lib"),
        libraries=list(dict.fromkeys(libraries + system_libraries)),
    )
