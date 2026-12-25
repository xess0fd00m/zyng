"""Thin wrappers around the ``uv`` CLI.

Every subprocess invocation in zyng funnels through :func:`_run` so that
logging, error handling, and environment merging live in one place. The other
functions only assemble the correct ``uv ...`` argv and delegate.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import List, Mapping, Optional, Sequence

UV = "uv"


def _run(
    argv: Sequence[str],
    cwd: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess:
    """Run ``argv`` as a subprocess -- the single choke point for all shell-outs.

    Args:
        argv: The full command argument vector (no shell).
        cwd: Working directory for the child process.
        env: Environment overrides; when given, merged onto ``os.environ``.
        check: Raise on non-zero exit when True.
        capture: When True, capture ``stdout`` as text (``stderr`` still
            inherits the terminal so progress stays visible). When False, all
            stdio is inherited so users see live output.

    Returns:
        The completed process.

    Raises:
        subprocess.CalledProcessError: If ``check`` and the exit code is non-zero.
    """
    argv = [str(a) for a in argv]
    full_env: Optional[Mapping[str, str]] = None
    if env is not None:
        full_env = {**os.environ, **env}
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            env=full_env,
            check=check,
            stdout=subprocess.PIPE if capture else None,
            text=True if capture else None,
        )
    except FileNotFoundError as exc:  # executable not on PATH
        raise RuntimeError(
            f"Command not found: {argv[0]!r}. Is it installed and on PATH?"
        ) from exc


def init_project(
    cwd: Path,
    name: Optional[str] = None,
    python: Optional[str] = None,
) -> None:
    """Initialise a uv-managed project (``uv init``) in ``cwd``."""
    argv: List[str] = [UV, "init", "--no-workspace"]
    if name is not None:
        argv += ["--name", name]
    if python is not None:
        argv += ["--python", python]
    _run(argv, cwd=cwd)


def venv(cwd: Path, python: Optional[str] = None) -> None:
    """Create the project virtual environment (``uv venv``)."""
    argv: List[str] = [UV, "venv"]
    if python is not None:
        argv += ["--python", python]
    _run(argv, cwd=cwd)


def sync(
    cwd: Path,
    dev: bool = True,
    no_install_project: bool = False,
    inexact: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    """Resolve and install dependencies (``uv sync``).

    Args:
        cwd: Project root.
        dev: Include the dev dependency group when True.
        no_install_project: Skip installing/building the root project itself
            (``--no-install-project``), syncing only its dependencies. uv
            captures a custom PEP 517 backend's build output and only shows
            it on failure, so installing the project normally hides zig's
            actual compile behind a static spinner; callers that want visible
            compile output should pass True here and build separately (see
            :func:`zyng.builder.develop`).
        inexact: Keep packages that are not in the lockfile (``--inexact``).
        env: Environment overrides merged onto ``os.environ`` (e.g. the zig
            compiler env, so the editable build compiles with zig rather than
            the system C compiler).
    """
    argv: List[str] = [UV, "sync"]
    if not dev:
        argv += ["--no-dev"]
    if no_install_project:
        argv += ["--no-install-project"]
    if inexact:
        argv += ["--inexact"]
    _run(argv, cwd=cwd, env=env)


def tool_dir() -> Path:
    """Return uv's shared tool-install directory (``uv tool dir``)."""
    result = _run([UV, "tool", "dir"], capture=True)
    return Path(result.stdout.strip())


def tool_install(spec: str) -> None:
    """Install (or confirm already installed) a shared uv tool env (``uv tool install <spec>``).

    Idempotent and near-instant when ``spec``'s package is already installed --
    uv only does real work the first time.
    """
    _run([UV, "tool", "install", spec])


def add(cwd: Path, packages: Sequence[str], dev: bool = False) -> None:
    """Record dependency(ies) and lock them (``uv add --no-sync``), without installing."""
    argv: List[str] = [UV, "add", "--no-sync"]
    if dev:
        argv += ["--dev"]
    argv += list(packages)
    _run(argv, cwd=cwd)


def remove(cwd: Path, packages: Sequence[str], dev: bool = False) -> None:
    """Drop dependency(ies) and relock (``uv remove --no-sync``), without uninstalling."""
    argv: List[str] = [UV, "remove", "--no-sync"]
    if dev:
        argv += ["--dev"]
    argv += list(packages)
    _run(argv, cwd=cwd)


def build_dist(
    cwd: Path,
    env: Optional[Mapping[str, str]] = None,
    python: Optional[str] = None,
    out_dir: Optional[Path] = None,
) -> None:
    """Build the sdist, then the wheel from that sdist (``uv build``).

    Args:
        cwd: Project root.
        env: Environment overrides merged onto ``os.environ`` (see
            :func:`zyng.builder.build_env`).
        python: Interpreter or version to build the wheel for.
        out_dir: Where to write them instead of ``dist/``.
    """
    argv: List[str] = [UV, "build"]
    if python is not None:
        argv += ["--python", python]
    if out_dir is not None:
        argv += ["--out-dir", str(out_dir)]
    _run(argv, cwd=cwd, env=env)


def publish(
    cwd: Path,
    files: Sequence[Path],
    index: Optional[str] = None,
    publish_url: Optional[str] = None,
    dry_run: bool = False,
) -> None:
    """Upload distributions (``uv publish``). Credentials are entirely uv's business."""
    argv: List[str] = [UV, "publish"]
    if index is not None:
        argv += ["--index", index]
    if publish_url is not None:
        argv += ["--publish-url", publish_url]
    if dry_run:
        argv += ["--dry-run"]
    argv += [str(f) for f in files]
    _run(argv, cwd=cwd)


def run(
    cwd: Path,
    argv: Sequence[str],
    env: Optional[Mapping[str, str]] = None,
    capture: bool = False,
    no_sync: bool = False,
) -> subprocess.CompletedProcess:
    """Run a command inside the project venv (``uv run <argv>``).

    Args:
        cwd: Project root.
        argv: Command and arguments to execute inside the venv.
        env: Environment overrides merged onto ``os.environ`` (e.g. the zig
            compiler env).
        capture: Capture stdout as text instead of inheriting it.
        no_sync: Pass ``--no-sync``, skipping ``uv run``'s implicit
            sync-and-build-the-project step. Callers that already keep the
            venv's dependencies up to date themselves (e.g. the dev loop's
            ``setup.py build_ext --inplace``, which would otherwise trigger a
            second, uncached compile of the extension through the project's
            own PEP 517 backend in a throwaway build-isolation env on every
            single call) should set this.

    Returns:
        The completed process.
    """
    argv = [UV, "run", *(["--no-sync"] if no_sync else []), *argv]
    return _run(argv, cwd=cwd, env=env, capture=capture)
