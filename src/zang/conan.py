"""Thin wrapper around the ``conan`` CLI (Conan 2.x).

Mirrors ``uvtool.py``'s single-choke-point pattern: every ``conan`` subprocess
invocation funnels through :func:`_run` so tests can stub it without spawning
real processes.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence

from zang import toolexe

CONAN = toolexe.resolve("conan")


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
            f"could not run conan ({argv[0]!r}). zang depends on Conan (https://conan.io) "
            "and installs it automatically -- if it's still missing, your zang install "
            "may be broken (e.g. installed without its dependencies); reinstall with "
            "'uv tool install --force zang'."
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"'{' '.join(argv)}' failed (exit {exc.returncode}); see conan's output above."
        ) from exc


class ConanPackage(NamedTuple):
    """Resolved include/lib output of a ``conan install`` for one package.

    Attributes:
        include: Absolute path to the package's primary include directory, or
            None if it declares none.
        lib: Absolute path to the package's primary lib directory, or None if
            it declares none (e.g. a header-only package).
        libraries: Linker library names Conan reports for this package
            (``cpp_info.libs``), e.g. ``["z"]`` for zlib.
    """

    include: Optional[Path]
    lib: Optional[Path]
    libraries: List[str]


def install(ref: str, options: Sequence[str], deploy_dir: Path) -> ConanPackage:
    """Install ``ref`` via Conan into ``deploy_dir`` and resolve its cpp_info.

    Uses Conan's built-in ``full_deploy`` deployer to vendor the package's
    files under ``deploy_dir``, then reads back ``conan install``'s
    ``--format=json`` graph output to resolve the deployed include/lib
    directories and linker library names directly from the package's
    ``cpp_info`` -- ``full_deploy`` rewrites those paths to point at the
    deployed copy, so this needs no guessing about its folder-naming scheme
    (which varies with profile settings such as build type/arch).

    Args:
        ref: Conan package reference, e.g. ``"fmt/10.2.1"``.
        options: Package options, e.g. ``["shared=False"]``, passed as
            ``-o <name>/*:<option>``.
        deploy_dir: Directory ``conan install`` deploys into.

    Returns:
        The resolved include/lib directories and linker library names.

    Raises:
        RuntimeError: If conan isn't installed, the install fails, or its
            output doesn't contain the requested package.

    Note:
        Only the requested package's own ``cpp_info`` is resolved -- if ``ref``
        transitively depends on other Conan packages, those aren't vendored
        automatically and must be added with their own ``add-c --conan`` call.
        A package with more than one ``includedirs``/``libdirs`` entry only
        has its first entry reflected here, matching the single-directory
        shape of ``[[tool.zang.c-dependencies]]``.

        Linker names are aggregated from *every* ``cpp_info`` entry, not just
        ``root``: packages that model themselves with Conan components (e.g.
        ``fmt``, whose actual ``libs``/``system_libs`` live under a component
        key like ``_fmt`` rather than being duplicated onto ``root``) would
        otherwise report an empty ``libraries`` list. Verified against a real
        ``conan install --requires=fmt/10.2.1`` -- ``root.libs`` is null there,
        while the ``_fmt`` component carries ``libs=["fmt"]`` and
        ``system_libs=["m"]``.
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
    for option in options:
        argv += ["-o", f"{name}/*:{option}"]

    result = _run(argv)
    try:
        graph = json.loads(result.stdout)["graph"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise RuntimeError(
            f"could not parse 'conan install --requires={ref}' JSON output"
        ) from exc

    node = next((n for n in graph["nodes"].values() if n.get("name") == name), None)
    if node is None:
        raise RuntimeError(
            f"'conan install --requires={ref}' did not report a package named "
            f"{name!r} in its dependency graph"
        )

    cpp_info = node.get("cpp_info") or {}
    root = cpp_info.get("root") or {}
    include_dirs = root.get("includedirs") or []
    lib_dirs = root.get("libdirs") or []

    libraries: List[str] = []
    for component in cpp_info.values():
        for lib in (component or {}).get("libs") or []:
            if lib not in libraries:
                libraries.append(lib)
        for lib in (component or {}).get("system_libs") or []:
            if lib not in libraries:
                libraries.append(lib)

    return ConanPackage(
        include=Path(include_dirs[0]) if include_dirs else None,
        lib=Path(lib_dirs[0]) if lib_dirs else None,
        libraries=libraries,
    )
