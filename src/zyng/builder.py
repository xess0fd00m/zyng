"""Compile a project with zig: in place for development, or into wheels.

All compiler setup lives in the generated ``setup.py``. This module only tells
it where zig is and what to build, through three environment variables:

* ``ZYNG_ZIG`` -- path of the zig binary (vendored projects leave it unset, so
  ``setup.py`` imports their own ``ziglang``);
* ``ZYNG_TARGET_ARCH`` -- CPU architecture of a cross-build;
* ``CFLAGS`` -- ``-O3`` for optimised builds, followed by the user's own flags.

Two ways a project can get ``ziglang``, per its ``[tool.zyng] vendor-zig``
flag:

* **shared (default)** -- one ``ziglang`` env, installed once via
  ``uv tool install`` and reused by every zyng project, avoiding a ~20,000
  file reinstall (the ``ziglang`` wheel bundles the full zig toolchain) on
  every new project.
* **vendored** (``--vendor-zig``) -- ``ziglang`` is a dev dependency of the
  project itself, installed into its own venv.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import sysconfig
import tempfile
from pathlib import Path
from typing import List, Optional, Sequence

from packaging.utils import parse_wheel_filename

from zyng import toolexe, uvtool
from zyng.project import Project

#: Version constraint used both for the vendored dev-dependency (see
#: ``pyproject.toml.j2``) and the shared ``uv tool install`` env, so the two
#: modes start from the same floor.
ZIGLANG_SPEC = "ziglang>=0.13"

#: CPU architectures ``build --target`` can cross-compile to.
CROSS_ARCHES = ("x86_64", "aarch64")

_PLATFORM_RE = re.compile(r"^(manylinux|musllinux)_(\d+)_(\d+)_(\w+)$")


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
        slashes, because the result ends up in compiler command strings that
        are split like a shell would, eating backslashes.
    """
    if vendor_zig:
        return "python"
    return str(_shared_ziglang_python()).replace("\\", "/")


def _shared_ziglang_python() -> Path:
    """Return the interpreter path inside the shared ``ziglang`` tool env, installing it if missing."""
    bin_dir = "Scripts" if sys.platform == "win32" else "bin"
    exe = "python.exe" if sys.platform == "win32" else "python"
    python_path = uvtool.tool_dir() / "ziglang" / bin_dir / exe
    if not python_path.exists():
        uvtool.tool_install(ZIGLANG_SPEC)
    return python_path


def zig_binary() -> Path:
    """Return the zig binary of the shared ``ziglang`` env, installing it if missing."""
    result = uvtool._run(
        [
            _shared_ziglang_python(),
            "-I",
            "-c",
            "import os, ziglang; print(os.path.dirname(ziglang.__file__))",
        ],
        capture=True,
    )
    return Path(result.stdout.strip()) / ("zig.exe" if sys.platform == "win32" else "zig")


def _target_arch(target: str) -> str:
    """Return the CPU architecture of ``target``, rejecting what cannot be cross-built."""
    if sys.platform == "linux":
        # setup.py takes the libc from the host Python, so only that one works.
        libc = "musl" if "musl" in sysconfig.get_config_var("EXT_SUFFIX") else "gnu"
        supported = {f"{arch}-linux-{libc}": arch for arch in CROSS_ARCHES}
        if target in supported:
            return supported[target]
        hint = "This machine can build: " + ", ".join(supported) + "."
    else:
        hint = "Cross-building is only supported on a Linux host."
    raise RuntimeError(
        f"Unsupported target {target!r}. {hint} Windows and macOS wheels must be "
        "built on that OS, because they need that platform's Python headers and "
        "import library."
    )


def build_env(
    project: Project,
    release: bool = False,
    target: Optional[str] = None,
) -> "dict[str, str]":
    """Return the environment variables the project's ``setup.py`` needs.

    Args:
        project: The project about to be built.
        release: Optimise with ``-O3``; the user's ``CFLAGS`` still come last.
        target: Cross-compile for this target (see :func:`_target_arch`).

    Raises:
        RuntimeError: If ``target`` cannot be cross-built here.
    """
    env: "dict[str, str]" = {}
    if target:
        env["ZYNG_TARGET_ARCH"] = _target_arch(target)
    if release:
        env["CFLAGS"] = " ".join(filter(None, ["-O3", os.environ.get("CFLAGS")]))
    if not project.vendor_zig:
        env["ZYNG_ZIG"] = str(zig_binary())
    return env


def develop(project: Project, release: bool = False) -> None:
    """Compile ``project``'s extensions in place, next to their sources.

    ``uv run --no-sync`` matters: a plain ``uv run`` would first install the
    project through an isolated build, compiling everything a second time and
    hiding the compiler's output.

    Args:
        project: The project to build.
        release: Optimise with ``-O3`` and recompile everything, since changed
            flags alone do not make ``build_ext`` rebuild.

    Raises:
        subprocess.CalledProcessError: If a subprocess fails.
    """
    env = build_env(project, release=release)
    uvtool.sync(project.root, no_install_project=True, inexact=True, env=env)
    argv = ["python", "setup.py", "build_ext", "--inplace"]
    if release:
        argv.append("--force")
    uvtool.run(project.root, argv, env=env, no_sync=True)


def build_wheel(
    project: Project,
    release: bool = True,
    target: Optional[str] = None,
    pythons: Sequence[str] = (),
    sdist: bool = True,
) -> List[Path]:
    """Build wheels (and the sdist) of ``project`` into ``dist/``.

    Each wheel is built from the sdist, in a temporary directory, so nothing
    left over from ``develop`` or another architecture can end up in it. On
    Linux nothing reaches ``dist/`` unless every wheel passes :func:`audit_wheel`.

    Args:
        project: The project to build.
        release: Optimise with ``-O3``.
        target: Cross-compile for this target.
        pythons: Python versions to build wheels for; defaults to the one in
            the project's venv, or uv's choice if there is no venv yet.
        sdist: Also keep the source distribution.

    Returns:
        The paths written.
    """
    env = build_env(project, release=release, target=target)
    if not pythons:
        bin_dir, exe = ("Scripts", "python.exe") if sys.platform == "win32" else ("bin", "python")
        venv_python = project.root / ".venv" / bin_dir / exe
        pythons = [str(venv_python) if venv_python.exists() else None]

    with tempfile.TemporaryDirectory(prefix="zyng-build-") as tmp:
        built: "dict[str, Path]" = {}
        for index, python in enumerate(pythons):
            out_dir = Path(tmp) / str(index)
            uvtool.build_dist(project.root, env=env, python=python, out_dir=out_dir)
            for wheel in out_dir.glob("*.whl"):
                if sys.platform == "linux":
                    audit_wheel(wheel)
                built[wheel.name] = wheel
            if sdist:
                for archive in out_dir.glob("*.tar.gz"):
                    built[archive.name] = archive

        dist = project.root / "dist"
        dist.mkdir(exist_ok=True)
        written = []
        for name, path in built.items():
            shutil.move(str(path), str(dist / name))
            written.append(dist / name)
    return written


def audit_wheel(wheel: Path) -> None:
    """Check with ``auditwheel`` that ``wheel`` runs wherever its tag says it does.

    Raises:
        RuntimeError: Naming the libraries and symbols that break the promise.
    """
    tags = {tag.platform for tag in parse_wheel_filename(wheel.name)[3]}
    if tags == {"any"}:
        return
    proc = uvtool._run(
        [toolexe.resolve("auditwheel"), "show", "--json", wheel],
        capture=True,
        check=False,
    )
    try:
        report = json.loads(proc.stdout)
        policy = report["overall_tag"]
    except (ValueError, KeyError):
        raise RuntimeError(f"auditwheel could not check {wheel.name}: {proc.stdout.strip()}")

    found = _PLATFORM_RE.match(policy)
    for tag in sorted(tags):
        claimed = _PLATFORM_RE.match(tag)
        if not claimed:
            continue  # bare linux_* promises nothing; `publish` refuses it
        if (
            found
            and found.group(1, 4) == claimed.group(1, 4)
            and (int(found[2]), int(found[3])) <= (int(claimed[2]), int(claimed[3]))
        ):
            continue
        raise RuntimeError(
            f"{wheel.name} is tagged {tag}, but auditwheel says it is only {policy}.\n"
            + "\n".join(_offenders(report, tag))
        )


def _offenders(report: dict, tag: str) -> List[str]:
    """Describe, from an auditwheel report, what keeps a wheel from meeting ``tag``."""
    lines = []
    upgrade = report.get("policy_upgrades", {}).get(tag, {})
    libs = set(report.get("external_libs", {})) | set(upgrade.get("libs_to_eliminate", []))
    if libs:
        lines.append("  needs libraries the wheel does not carry: " + ", ".join(sorted(libs)))
    for lib, symbols in upgrade.get("blacklisted_symbols", {}).items():
        lines.append(f"  forbidden symbols from {lib}: {', '.join(symbols)}")
    # A glibc that is too new only shows up as versioned symbols.
    claimed = _PLATFORM_RE.match(tag)
    limit = (int(claimed[2]), int(claimed[3]))
    for lib, versions in report.get("versioned_symbols", {}).items():
        # Not every GLIBC_ entry is a number (GLIBC_PRIVATE, GLIBC_ABI_DT_RELR).
        newer = [
            v
            for v in versions
            if (number := re.match(r"GLIBC_(\d+)\.(\d+)", v))
            and (int(number[1]), int(number[2])) > limit
        ]
        if newer:
            lines.append(f"  symbols too new from {lib}: {', '.join(newer)}")
    return lines or ["  run `auditwheel show` on the wheel for details"]
