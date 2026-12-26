"""Command-line interface for ``zyng`` (Typer application).

Command map (CLI name -> function):
    init       -> init         create a project (``new`` is a hidden alias)
    develop    -> develop      compile the Cython extension(s) in place
    build      -> build        build an optimised wheel and sdist into dist/
    publish    -> publish      upload this version's files from dist/ (uv publish)
    add        -> add          add a Python dependency (uv add)
    remove     -> remove       remove a Python dependency (uv remove)
    add-c      -> add_c        add a C/C++ dependency (Conan <ref> by default, --include <dir>, or --git <url>)
    remove-c   -> remove_c     remove a local C/C++ dependency
    gen-stubs  -> gen_stubs    generate a Cython .pxd from a C dependency's headers
    run        -> run          run a command inside the project venv (uv run)
    test       -> test         run the project test suite (pytest)
    clean      -> clean        remove build artefacts
    info       -> info         print resolved project configuration
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator, List, Optional
from urllib.parse import urlsplit, urlunsplit

import tomlkit
import typer
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from zyng import builder, conan, gitdep, pyi, scaffold, stubgen, uvtool
from zyng.project import CDependency, CDependencySource, Project, update_c_dependencies

app = typer.Typer(
    name="zyng",
    help="Scaffold and manage Cython projects compiled with zig and managed by uv.",
    add_completion=False,
    invoke_without_command=True,
)

console = Console()
err_console = Console(stderr=True)

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")

_GENERIC_INCLUDE_DIRNAMES = {"include", "includes", "headers", "header", "hdr", "inc"}


def _name_from_git_url(url: str) -> str:
    """Infer a dependency name from a git URL's last path segment, e.g. 'libdbf' from '.../quentindemetz/libdbf'."""
    trimmed = url.rstrip("/")
    if trimmed.endswith(".git"):
        trimmed = trimmed[: -len(".git")]
    return trimmed.rsplit("/", 1)[-1]


def _name_from_conan_ref(ref: str) -> str:
    """Infer a dependency name from a Conan reference's package part, e.g. 'fmt' from 'fmt/10.2.1'."""
    return ref.split("/", 1)[0]


def _name_from_include_dir(include: Path) -> str:
    """Infer a dependency name from a local include directory.

    A generic directory name (include/, headers/, ...) carries no identity of
    its own -- fall back to the parent directory's name in that case (e.g.
    '.../zlib/include' -> 'zlib').
    """
    if include.name.lower() in _GENERIC_INCLUDE_DIRNAMES and include.parent.name:
        return include.parent.name
    return include.name


@app.callback(invoke_without_command=True)
def _main(ctx: typer.Context) -> None:
    """Print help and exit cleanly when no sub-command is given."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit(0)


def _load_project() -> Project:
    """Locate and load the current zyng project, or exit cleanly."""
    try:
        return Project.find()
    except FileNotFoundError as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


def _scaffold_and_setup(
    root: Path,
    name: str,
    python: str,
    no_git: bool,
    no_sync: bool = False,
    vendor_zig: bool = False,
) -> None:
    """Render the project, optionally create the venv and compile, and init git."""
    scaffold.render_project(root, name=name, python=python, vendor_zig=vendor_zig)
    pyi.refresh(Project.load(root))
    console.print(f"  scaffolded [bold]{name}[/] into [cyan]{escape(str(root))}[/]")

    if no_sync:
        console.print(
            "  skipped venv/sync (--no-sync); run [cyan]zyng develop[/] when ready"
        )
    else:
        if not (root / ".venv").exists():
            uvtool.venv(root, python=python)
        # Not a plain 'uv sync', which would compile the project through uv's
        # build step and hide zig's output behind a spinner.
        builder.develop(Project.load(root))
        console.print("  installed dependencies and compiled the extension with zig")

    if not no_git and not any((d / ".git").exists() for d in [root, *root.parents]):
        if shutil.which("git"):
            uvtool._run(["git", "init", "-q"], cwd=root)
            console.print("  initialised git repository")
        else:
            err_console.print(
                "[yellow]warning:[/] git not found on PATH; skipping 'git init'"
            )


def _create_project(
    name: Optional[str],
    python: str,
    no_git: bool,
    no_sync: bool,
    vendor_zig: bool,
) -> None:
    """Back ``init`` and ``new``: into ``./<name>/``, or the current directory."""
    root = (Path.cwd() / name) if name is not None else Path.cwd()
    # A directory name such as "My Project" is not a valid distribution name.
    project_name = re.sub(r"[^A-Za-z0-9._-]+", "-", root.name).strip("._-") or "project"

    if name is not None:
        if root.exists() and any(root.iterdir()):
            err_console.print(
                f"[bold red]Error:[/] destination [cyan]{escape(str(root))}[/] already "
                "exists and is not empty."
            )
            raise typer.Exit(1)
    else:
        taken = [
            path.relative_to(root).as_posix()
            for _, path in scaffold.output_paths(root, project_name)
            if path.exists() or path.is_symlink()
        ]
        if taken:
            err_console.print(
                "[bold red]Error:[/] not overwriting existing files: " + escape(", ".join(taken))
            )
            raise typer.Exit(1)

    try:
        root.mkdir(parents=True, exist_ok=True)
        _scaffold_and_setup(root, project_name, python, no_git, no_sync, vendor_zig)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)

    console.print(f"[bold green]Created[/] project [bold]{project_name}[/]. Next:")
    steps = [f"cd {shlex.quote(name)}"] if name is not None else []
    for step in [*steps, "zyng test", "zyng build", "zyng publish"]:
        console.print(f"  {step}", markup=False, highlight=False, soft_wrap=True)


_PYTHON_OPTION = typer.Option(
    "3.11",
    "--python",
    help="Minimum Python version for the generated project (requires-python).",
)
_NO_GIT_OPTION = typer.Option(False, "--no-git", help="Do not run 'git init'.")
_NO_SYNC_OPTION = typer.Option(
    False,
    "--no-sync",
    help="Only render project files; skip the venv, dependencies and first compile.",
)
_VENDOR_ZIG_OPTION = typer.Option(
    False,
    "--vendor-zig",
    help=(
        "Pin 'ziglang' as this project's own dev dependency instead of using "
        "the zig install shared across all zyng projects."
    ),
)


@app.command()
def init(
    name: Optional[str] = typer.Argument(
        None, help="New directory to create; without it, use the current directory."
    ),
    python: str = _PYTHON_OPTION,
    no_git: bool = _NO_GIT_OPTION,
    no_sync: bool = _NO_SYNC_OPTION,
    vendor_zig: bool = _VENDOR_ZIG_OPTION,
) -> None:
    """Create a Cython project with a demo module and tests."""
    _create_project(name, python, no_git, no_sync, vendor_zig)


@app.command(hidden=True)
def new(
    name: str = typer.Argument(..., help="Project name; also the new directory name."),
    python: str = _PYTHON_OPTION,
    no_git: bool = _NO_GIT_OPTION,
    no_sync: bool = _NO_SYNC_OPTION,
    vendor_zig: bool = _VENDOR_ZIG_OPTION,
) -> None:
    """Alias of ``init NAME``."""
    _create_project(name, python, no_git, no_sync, vendor_zig)


def _refresh_pyi(project: Project, quiet: bool = False) -> None:
    """Regenerate the modules' ``.pyi`` files and say what happened."""
    written, kept, problem = pyi.refresh(project)
    for path in written:
        console.print(f"[bold green]Updated[/] {path.relative_to(project.root).as_posix()}")
    if quiet:
        return
    for path in kept:
        console.print(
            f"[yellow]note:[/] {path.relative_to(project.root).as_posix()} is written by hand; "
            "delete it to have zyng generate it."
        )
    if problem:
        err_console.print(f"[yellow]warning:[/] no .pyi for {escape(problem)}")


def _develop(project: Project, release: bool = False, quiet: bool = True) -> None:
    """Compile in place and refresh the stubs, or exit cleanly."""
    # First, because an editor can use the stubs even when compiling fails.
    _refresh_pyi(project, quiet)
    try:
        builder.develop(project, release=release)
    except Exception as exc:
        err_console.print(f"[bold red]Build failed:[/] {escape(str(exc))}")
        raise typer.Exit(1)


@app.command()
def develop(
    release: bool = typer.Option(
        False,
        "--release",
        help="Recompile everything optimised (-O3) instead of the default (-O2).",
    ),
) -> None:
    """Compile the project's Cython extension(s) in place using zig."""
    project = _load_project()
    mode = "release (-O3)" if release else "debug (-O2)"
    console.print(f"Compiling [bold]{project.package}[/] ({mode})...")
    _develop(project, release, quiet=False)
    console.print("[bold green]Build complete.[/]")


@app.command()
def build(
    target: Optional[str] = typer.Option(
        None,
        "--target",
        help="Cross-build on Linux: x86_64-linux-gnu or aarch64-linux-gnu "
        "(-musl on a musl host).",
    ),
    python: List[str] = typer.Option(
        [],
        "--python",
        help="Python version to build a wheel for; repeatable. Defaults to the project venv's.",
    ),
    no_sdist: bool = typer.Option(False, "--no-sdist", help="Only keep the wheel(s)."),
    debug: bool = typer.Option(False, "--debug", help="Build with -O2 instead of -O3."),
) -> None:
    """Build an optimised wheel and sdist into dist/."""
    project = _load_project()
    _refresh_pyi(project)
    try:
        written = builder.build_wheel(
            project,
            release=not debug,
            target=target,
            pythons=python,
            sdist=not no_sdist,
        )
    except Exception as exc:
        err_console.print(f"[bold red]Build failed:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print("[bold green]Built:[/]")
    for path in written:
        _print_file(project, path)
    if target:
        console.print(
            f"[yellow]note:[/] cross-built for {target}: not imported or tested on this machine."
        )


def _print_file(project: Project, path: Path) -> None:
    """Print one distribution file with its size."""
    size = path.stat().st_size / 1024
    console.print(
        f"  {path.relative_to(project.root).as_posix()} ({size:.1f} KiB)",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


def _distributions(project: Project) -> List[Path]:
    """Return the files in dist/ that belong to this project's current version."""
    table = tomlkit.parse(project.pyproject_path.read_text(encoding="utf-8")).get("project", {})
    if "name" not in table or "version" not in table:
        raise RuntimeError("pyproject.toml needs a static [project] name and version.")
    wanted = (canonicalize_name(str(table["name"])), Version(str(table["version"])))

    found = []
    for path in sorted((project.root / "dist").glob("*")):
        try:
            if path.name.endswith(".whl"):
                name, version = parse_wheel_filename(path.name)[:2]
            else:
                name, version = parse_sdist_filename(path.name)
        except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
            continue
        if (name, version) == wanted:
            found.append(path)
    if not found:
        raise RuntimeError(
            f"Nothing in dist/ for {table['name']} {table['version']}; run 'zyng build' first."
        )
    bare = [
        p.name
        for p in found
        if p.suffix == ".whl"
        and any(t.platform.startswith("linux_") for t in parse_wheel_filename(p.name)[3])
    ]
    if bare:
        raise RuntimeError(
            "PyPI rejects wheels tagged plain linux_*: " + ", ".join(bare) + ". "
            "Delete them and run 'zyng build'."
        )
    built = min(p.stat().st_mtime for p in found)
    changed = next((p for p in _build_inputs(project) if p.stat().st_mtime > built), None)
    if changed is not None:
        raise RuntimeError(
            f"{changed.relative_to(project.root).as_posix()} changed after dist/ was built; "
            "run 'zyng build' again."
        )
    return found


def _build_inputs(project: Project) -> Iterator[Path]:
    """Yield the files a wheel is made from, without what building leaves among them."""
    yield project.pyproject_path
    yield project.root / "setup.py"
    for directory in ("src", "include", "lib"):
        for path in (project.root / directory).rglob("*"):
            generated = "__pycache__" in path.parts or any(
                part.endswith(".egg-info") for part in path.parts
            )
            if path.is_file() and not generated and path.suffix not in (".so", ".pyd"):
                yield path


def _without_credentials(url: str) -> str:
    """Drop any ``user:password@`` from ``url`` before printing it."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1]))


@app.command()
def publish(
    index: Optional[str] = typer.Option(
        None, "--index", help="Name of an index configured in pyproject.toml."
    ),
    publish_url: Optional[str] = typer.Option(
        None, "--publish-url", help="Upload endpoint; default is PyPI."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Check everything, upload nothing."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """Upload this version's wheels and sdist from dist/ (credentials: see 'uv publish')."""
    project = _load_project()
    try:
        files = _distributions(project)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)

    pyproject = tomlkit.parse(project.pyproject_path.read_text(encoding="utf-8"))
    uv_table = pyproject.get("tool", {}).get("uv", {})
    url = publish_url or os.environ.get("UV_PUBLISH_URL") or str(uv_table.get("publish-url", ""))
    index_name = index or os.environ.get("UV_PUBLISH_INDEX")
    if index_name:
        destination = f"index '{index_name}'"
    elif url:
        destination = _without_credentials(url)
    else:
        destination = "PyPI (https://upload.pypi.org/legacy/)"

    for path in files:
        _print_file(project, path)
    console.print(f"Destination: {destination}", markup=False, highlight=False, soft_wrap=True)
    if not (yes or dry_run):
        typer.confirm("Upload these files?", abort=True)

    try:
        uvtool.publish(
            project.root, files, index=index, publish_url=publish_url, dry_run=dry_run
        )
    except subprocess.CalledProcessError as exc:
        # Not str(exc): it repeats the command line, URL included.
        err_console.print(f"[bold red]Error:[/] 'uv publish' failed (exit {exc.returncode}).")
        raise typer.Exit(exc.returncode)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    if dry_run:
        console.print("Dry run: nothing was uploaded.")


def _numpy_requirement(packages: List[str]) -> Optional[str]:
    """Return the entry of ``packages`` that asks for numpy, if any."""
    for package in packages:
        try:
            if canonicalize_name(Requirement(package).name) == "numpy":
                return package
        except InvalidRequirement:  # a URL or a path
            continue
    return None


def _set_numpy_build_requirement(project: Project, requirement: Optional[str]) -> None:
    """Put ``requirement`` in [build-system].requires, or take numpy out when None.

    ``setup.py`` adds numpy's headers only when it is listed there.
    """
    doc = tomlkit.parse(project.pyproject_path.read_text(encoding="utf-8"))
    requires = doc["build-system"]["requires"]
    for i in reversed(range(len(requires))):
        if _numpy_requirement([str(requires[i])]):
            del requires[i]
    if requirement is not None:
        # setup.py looks for the lower-case name, whatever the user typed.
        entry = Requirement(requirement)
        entry.name = "numpy"
        requires.append(str(entry))
    project.pyproject_path.write_text(tomlkit.dumps(doc), encoding="utf-8")


@app.command()
def add(
    packages: List[str] = typer.Argument(..., help="Python distribution(s) to add."),
    dev: bool = typer.Option(
        False,
        "--dev",
        help="Add to the 'dev' dependency group instead of project dependencies.",
    ),
) -> None:
    """Add Python dependency(ies) to the project (delegates to ``uv add``)."""
    project = _load_project()
    try:
        # Record first, install after: compiling a module that already says
        # 'cimport numpy' would fail before numpy is a build requirement.
        uvtool.add(project.root, packages, dev=dev)
        numpy = _numpy_requirement(packages)
        if numpy:
            _set_numpy_build_requirement(project, numpy)
        uvtool.sync(project.root, no_install_project=True, inexact=True)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


@app.command()
def remove(
    packages: List[str] = typer.Argument(..., help="Python distribution(s) to remove."),
    dev: bool = typer.Option(
        False,
        "--dev",
        help="Remove from the 'dev' dependency group instead of project dependencies.",
    ),
) -> None:
    """Remove Python dependency(ies) from the project (delegates to ``uv remove``)."""
    project = _load_project()
    try:
        uvtool.remove(project.root, packages, dev=dev)
        if _numpy_requirement(packages):
            doc = tomlkit.parse(project.pyproject_path.read_text(encoding="utf-8"))
            runtime = [str(d) for d in doc.get("project", {}).get("dependencies", [])]
            # 'remove --dev numpy' must not break a runtime dependency on it.
            if not _numpy_requirement(runtime):
                _set_numpy_build_requirement(project, None)
        uvtool.sync(project.root, no_install_project=True)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


def _generate_stubs(project: Project, include_dir: Path, name: str, header: Optional[str]) -> None:
    """Generate a library's ``.pxd`` and show how to import from it."""
    stub = stubgen.generate(
        [gitdep.zig_path(project)],
        include_dir,
        name,
        include_dir / header if header is not None else None,
        target=project.zig_target(),
    )
    console.print(
        f"[bold green]Generated[/] {stub.path.relative_to(project.root).as_posix()} "
        f"from {stub.header} ({len(stub.names)} names). Use it in a .pyx, for example:\n"
        f"  [cyan]from {stub.module} cimport {stub.example}[/]"
    )
    if stub.skipped:
        console.print(
            f"  {stub.skipped} declarations Cython cannot express (such as templates) were left "
            "out; the end of the file lists them."
        )


@app.command("add-c")
def add_c(
    name: Optional[str] = typer.Argument(
        None,
        help="With --include/--conan/--git: name for this C/C++ dependency (inferred "
        "from --git/--conan/--include when omitted -- override with --name instead of "
        "passing it positionally). Alone, with no source flag: a Conan ref, shorthand "
        "for --conan, e.g. 'zyng add-c fmt/10.2.1'.",
    ),
    name_opt: Optional[str] = typer.Option(
        None,
        "--name",
        help="Explicit name override, same effect as the positional NAME. Pass one or the other, not both.",
    ),
    include: Optional[Path] = typer.Option(
        None,
        "--include",
        exists=True,
        file_okay=False,
        help="Directory of headers to copy into include/<name>. Mutually exclusive with --conan/--git.",
    ),
    lib: Optional[Path] = typer.Option(
        None,
        "--lib",
        exists=True,
        file_okay=False,
        help="Directory of prebuilt libraries to copy into lib/<name> (omit for header-only deps). Only valid with --include.",
    ),
    library: List[str] = typer.Option(
        [],
        "--library",
        help="Linker library name(s) (-l<name>). Defaults to <name> if omitted (--include/--git), "
        "or to Conan's reported libs (--conan).",
    ),
    conan_ref: Optional[str] = typer.Option(
        None,
        "--conan",
        help="Conan package reference to install, e.g. 'fmt/10.2.1'. Mutually exclusive with --include/--lib/--git.",
    ),
    conan_option: List[str] = typer.Option(
        [],
        "--conan-option",
        help="Conan package option(s), e.g. 'shared=False'. Only valid with --conan.",
    ),
    git_url: Optional[str] = typer.Option(
        None,
        "--git",
        help="Git URL to clone and build. Mutually exclusive with --include/--lib/--conan.",
    ),
    git_rev: Optional[str] = typer.Option(
        None,
        "--rev",
        help="Branch/tag/commit to check out (only with --git). Defaults to the repo's default branch.",
    ),
    cmake_option: List[str] = typer.Option(
        [],
        "--cmake-option",
        help="CMake variable to set, e.g. 'BUILD_TESTS=OFF' (repeatable). Only valid with --git.",
    ),
    git_build: Optional[str] = typer.Option(
        None,
        "--build",
        help="Build recipe for --git: 'cmake', 'configure' (Autotools; bootstraps via "
        "autoreconf if needed), or 'plain' (no build step -- repo already ships "
        "include/ and lib/ at its root). Auto-detected from the clone's contents "
        "when omitted.",
    ),
    git_target: Optional[str] = typer.Option(
        None,
        "--target",
        help="Zig target triple to cross-compile this git dependency for (only valid with "
        "--git, e.g. 'aarch64-linux-gnu'). For a Linux triple 'zyng build' supports, pass "
        "it to 'zyng build --target' too, so the extension is compiled to match.",
    ),
    header: Optional[str] = typer.Option(
        None,
        "--header",
        help="Main header, relative to the library's include directory, to generate the .pxd "
        "from. Guessed from the library's name by default.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing dependency with the same name.",
    ),
) -> None:
    """Vendor a C/C++ dependency (a Conan package by default, a local directory, or a git checkout) and register it."""
    project = _load_project()

    sources_given = sum(x is not None for x in (conan_ref, git_url, include))

    # Conan is zyng's default C/C++ dependency source: a bare positional NAME
    # with no --include/--conan/--git is shorthand for `--conan NAME`, so
    # `zyng add-c fmt/10.2.1` needs no flag at all. Once consumed as a ref,
    # it no longer plays its other role (a label override), freeing --name
    # to still set one, e.g. `zyng add-c fmt/10.2.1 --name myfmt`.
    if sources_given == 0 and name is not None:
        conan_ref = name
        name = None
        sources_given = 1

    if name is not None and name_opt is not None:
        err_console.print(
            "[bold red]Error:[/] pass the dependency name either positionally or via --name, not both."
        )
        raise typer.Exit(1)
    explicit_name = name if name is not None else name_opt

    if conan_ref is not None and git_url is not None:
        err_console.print("[bold red]Error:[/] --conan and --git are mutually exclusive.")
        raise typer.Exit(1)
    if (conan_ref is not None or git_url is not None) and (include is not None or lib is not None):
        err_console.print(
            "[bold red]Error:[/] --conan/--git are mutually exclusive with --include/--lib."
        )
        raise typer.Exit(1)
    if sources_given == 0:
        err_console.print(
            "[bold red]Error:[/] pass one of --include DIR (local dependency), "
            "a Conan ref (e.g. 'zyng add-c fmt/10.2.1', shorthand for --conan fmt/10.2.1), "
            "or --git URL."
        )
        raise typer.Exit(1)
    if conan_ref is None and conan_option:
        err_console.print("[bold red]Error:[/] --conan-option only applies with --conan.")
        raise typer.Exit(1)
    if git_url is None and git_rev is not None:
        err_console.print("[bold red]Error:[/] --rev only applies with --git.")
        raise typer.Exit(1)
    if git_url is None and cmake_option:
        err_console.print("[bold red]Error:[/] --cmake-option only applies with --git.")
        raise typer.Exit(1)
    if git_url is None and git_build is not None:
        err_console.print("[bold red]Error:[/] --build only applies with --git.")
        raise typer.Exit(1)
    if git_url is None and git_target is not None:
        err_console.print("[bold red]Error:[/] --target only applies with --git.")
        raise typer.Exit(1)

    if explicit_name is not None:
        name = explicit_name
    elif git_url is not None:
        name = _name_from_git_url(git_url)
    elif conan_ref is not None:
        name = _name_from_conan_ref(conan_ref)
    else:
        name = _name_from_include_dir(include)

    if not _NAME_RE.match(name):
        err_console.print(
            f"[bold red]Error:[/] {escape(repr(name))} is not a valid dependency name "
            "(use letters, digits, '_' or '-', starting with a letter or '_'); "
            f"pass --name to override{' the inferred value' if explicit_name is None else ''}."
        )
        raise typer.Exit(1)

    if project.find_c_dependency(name) is not None and not force:
        err_console.print(
            f"[bold red]Error:[/] a C dependency named [cyan]{name}[/] already exists. "
            f"Use --force, --name to pick a different name, or 'zyng remove-c {name}' first."
        )
        raise typer.Exit(1)

    dest_include = project.include_dir / name
    dest_lib = project.lib_dir / name

    if conan_ref is not None:
        with tempfile.TemporaryDirectory(prefix="zyng-conan-") as deploy_dir:
            try:
                package = conan.install(project, conan_ref, conan_option, Path(deploy_dir))
            except RuntimeError as exc:
                err_console.print(f"[bold red]Error installing Conan package:[/] {escape(str(exc))}")
                raise typer.Exit(1)

            if package.include is None:
                err_console.print(
                    f"[bold red]Error:[/] Conan package [cyan]{conan_ref}[/] reported no "
                    "include directory; nothing to vendor."
                )
                raise typer.Exit(1)

            try:
                if dest_include.exists():
                    shutil.rmtree(dest_include)
                shutil.copytree(package.include, dest_include)
                if package.lib is not None:
                    if dest_lib.exists():
                        shutil.rmtree(dest_lib)
                    shutil.copytree(package.lib, dest_lib)
            except Exception as exc:
                err_console.print(
                    f"[bold red]Error copying Conan package files:[/] {escape(str(exc))}"
                )
                raise typer.Exit(1)

        has_lib = package.lib is not None
        libraries = list(library) if library else list(package.libraries)
        source: Optional[CDependencySource] = CDependencySource(
            kind="conan", ref=conan_ref, options=list(conan_option)
        )

    elif git_url is not None:
        with tempfile.TemporaryDirectory(prefix="zyng-git-") as scratch:
            scratch_path = Path(scratch)
            try:
                result = gitdep.fetch_and_build(
                    project,
                    git_url,
                    git_rev,
                    git_build,
                    scratch_path / "src",
                    scratch_path / "install",
                    target=git_target,
                    cmake_options=cmake_option,
                )
            except RuntimeError as exc:
                err_console.print(f"[bold red]Error building git dependency:[/] {escape(str(exc))}")
                raise typer.Exit(1)

            if result.include is None:
                err_console.print(
                    f"[bold red]Error:[/] no include/ directory found for [cyan]{git_url}[/] "
                    f"(--build {result.build_recipe}); nothing to vendor."
                )
                raise typer.Exit(1)

            try:
                if dest_include.exists():
                    shutil.rmtree(dest_include)
                shutil.copytree(result.include, dest_include)
                if result.lib is not None:
                    if dest_lib.exists():
                        shutil.rmtree(dest_lib)
                    shutil.copytree(result.lib, dest_lib)
            except Exception as exc:
                err_console.print(
                    f"[bold red]Error copying git dependency files:[/] {escape(str(exc))}"
                )
                raise typer.Exit(1)

        has_lib = result.lib is not None
        if library:
            libraries = list(library)
        elif has_lib:
            libraries = [name]
            console.print(
                f"[yellow]note:[/] no --library given; assuming linker name '{name}'. "
                "Override with --library if the actual library file differs "
                "(e.g. zlib's binary is 'libz', not 'libzlib')."
            )
        else:
            libraries = []
        if git_build is None:
            console.print(f"[yellow]note:[/] no --build given; auto-detected '{result.build_recipe}'.")
        if git_target:
            if re.fullmatch(r"(x86_64|aarch64)-linux-(gnu|musl)", git_target):
                advice = (
                    f"run [cyan]zyng build --target {git_target}[/] too, so the extension "
                    "itself is compiled for the same target."
                )
            else:
                advice = "'zyng build' only cross-builds for Linux, so build the wheel on that OS."
            console.print(f"[yellow]note:[/] built for target '{git_target}' -- {advice}")
        source = CDependencySource(
            kind="git",
            url=git_url,
            rev=git_rev,
            build=result.build_recipe,
            options=list(cmake_option),
        )

    else:
        has_lib = lib is not None
        try:
            if dest_include.exists():
                shutil.rmtree(dest_include)
            shutil.copytree(include, dest_include)
            if lib is not None:
                if dest_lib.exists():
                    shutil.rmtree(dest_lib)
                shutil.copytree(lib, dest_lib)
        except Exception as exc:
            err_console.print(f"[bold red]Error copying dependency files:[/] {escape(str(exc))}")
            raise typer.Exit(1)

        if library:
            libraries = list(library)
        elif has_lib:
            # Only default a -l<name> link flag when a lib/ dir was actually
            # copied -- a header-only dependency has no library file to link.
            libraries = [name]
            console.print(
                f"[yellow]note:[/] no --library given; assuming linker name '{name}'. "
                "Override with --library if the actual library file differs "
                "(e.g. zlib's binary is 'libz', not 'libzlib')."
            )
        else:
            libraries = []
        source = None

    dep = CDependency(
        name=name,
        include=dest_include.relative_to(project.root).as_posix(),
        lib=dest_lib.relative_to(project.root).as_posix() if has_lib else None,
        libraries=libraries,
        source=source,
    )
    deps = [d for d in project.c_dependencies if d.name != name] + [dep]
    try:
        update_c_dependencies(project.pyproject_path, deps)
    except Exception as exc:
        shutil.rmtree(dest_include, ignore_errors=True)
        if has_lib:
            shutil.rmtree(dest_lib, ignore_errors=True)
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        err_console.print("[yellow]Reverted copied files; no changes were kept.[/]")
        raise typer.Exit(1)

    detail = f"include={dep.include}"
    if dep.lib:
        detail += f", lib={dep.lib}"
    detail += f", libraries={','.join(libraries)}"
    console.print(f"[bold green]Added[/] C dependency [bold]{name}[/] ({detail}).")

    _refresh_pyi(project)

    # Declarations are a convenience: the library itself is registered by now,
    # so failing to generate them must not undo that.
    try:
        _generate_stubs(project, dest_include, name, header)
    except RuntimeError as exc:
        err_console.print(
            f"[yellow]warning:[/] {name} was added, but there is nothing to cimport yet: "
            f"{escape(str(exc))}\n"
            f"Choose a header with 'zyng gen-stubs {name} --header <file>', or declare what you "
            "need yourself with 'cdef extern from'."
        )
    else:
        return

    console.print("Run [cyan]zyng develop[/] to pick it up.")


@app.command("gen-stubs")
def gen_stubs(
    name: str = typer.Argument(..., help="Name of a registered C dependency to generate a .pxd for."),
    header: Optional[str] = typer.Option(
        None,
        "--header",
        help="Main header, relative to include/<name>. Guessed from the library's name by default.",
    ),
) -> None:
    """Generate (or regenerate) a Cython .pxd for a registered C dependency's headers."""
    project = _load_project()
    dep = project.find_c_dependency(name)
    if dep is None or dep.include is None:
        err_console.print(
            f"[bold red]Error:[/] no C dependency named [cyan]{name}[/] with an include directory."
        )
        raise typer.Exit(1)

    try:
        _generate_stubs(project, project.root / dep.include, name, header)
    except RuntimeError as exc:
        err_console.print(f"[bold red]Error generating stubs:[/] {escape(str(exc))}")
        raise typer.Exit(1)


@app.command("remove-c")
def remove_c(
    name: str = typer.Argument(..., help="Name of the C dependency to remove."),
    keep_files: bool = typer.Option(
        False,
        "--keep-files",
        help="Keep the copied include/lib directories on disk.",
    ),
) -> None:
    """Remove a registered C/C++ dependency, and its copied files by default."""
    project = _load_project()
    if project.find_c_dependency(name) is None:
        err_console.print(f"[bold red]Error:[/] no C dependency named [cyan]{name}[/].")
        raise typer.Exit(1)

    remaining = [d for d in project.c_dependencies if d.name != name]
    try:
        update_c_dependencies(project.pyproject_path, remaining)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)

    if not keep_files:
        shutil.rmtree(project.include_dir / name, ignore_errors=True)
        shutil.rmtree(project.lib_dir / name, ignore_errors=True)

    console.print(f"[bold green]Removed[/] C dependency [bold]{name}[/].")


def _run_in_venv(project: Project, cmd: List[str]) -> None:
    """``uv run`` with ``src/`` importable; a failing command raises with its exit code."""
    paths = [str(project.root / "src"), os.environ.get("PYTHONPATH")]
    uvtool.run(
        project.root,
        cmd,
        env={"PYTHONPATH": os.pathsep.join(filter(None, paths))},
        no_sync=True,
    )


@app.command(
    context_settings={
        "allow_extra_args": True,
        "ignore_unknown_options": True,
        # Everything after the command, '--help' included, belongs to it.
        "allow_interspersed_args": False,
    },
)
def run(
    ctx: typer.Context,
    args: Optional[List[str]] = typer.Argument(
        None, help="Command and arguments to run inside the project venv."
    ),
    no_build: bool = typer.Option(False, "--no-build", help="Do not compile first."),
) -> None:
    """Compile what changed, then run a command in the project's venv."""
    project = _load_project()
    cmd: List[str] = list(args or [])
    cmd += list(ctx.args)
    if not cmd:
        err_console.print("[bold red]Error:[/] no command given to run.")
        raise typer.Exit(1)
    if not no_build:
        _develop(project)
    try:
        _run_in_venv(project, cmd)
    except subprocess.CalledProcessError as exc:
        raise typer.Exit(exc.returncode)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def test(
    ctx: typer.Context,
    args: Optional[List[str]] = typer.Argument(
        None, help="Extra arguments forwarded to pytest."
    ),
) -> None:
    """Compile what changed, then run the project's tests (pytest)."""
    project = _load_project()
    extra: List[str] = list(args or [])
    extra += list(ctx.args)
    _develop(project)
    try:
        _run_in_venv(project, ["pytest", *extra])
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 5:
            console.print("[yellow]warning:[/] no tests collected.")
            return
        raise typer.Exit(exc.returncode)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


@app.command()
def clean() -> None:
    """Remove build artefacts (build/, dist/, *.egg-info, generated C, *.so/*.pyd)."""
    project = _load_project()
    root = project.root
    src = root / "src"
    removed: List[str] = []

    def _rm(path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink()  # a link is removed, never what it points to
        elif path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            return
        removed.append(path.relative_to(root).as_posix())

    def _generated_by_cython(path: Path) -> bool:
        with path.open("rb") as handle:
            return b"Generated by Cython" in handle.readline()

    for path in [root / "build", root / "dist", *root.glob("*.egg-info"), *src.glob("**/*.egg-info")]:
        _rm(path)
    for pattern in ("**/*.so", "**/*.pyd"):
        for path in src.glob(pattern):
            _rm(path)
    for pattern in ("**/*.c", "**/*.cpp"):
        for path in src.glob(pattern):
            if path.is_file() and _generated_by_cython(path):
                _rm(path)

    if removed:
        console.print("[bold green]Cleaned:[/] " + escape(", ".join(sorted(removed))))
    else:
        console.print("Nothing to clean.")


@app.command()
def info() -> None:
    """Print the project's resolved configuration and environment."""
    project = _load_project()

    cfg = Table(title="zyng project", show_header=False, title_justify="left")
    cfg.add_column("key", style="bold cyan")
    cfg.add_column("value")
    cfg.add_row("root", str(project.root))
    cfg.add_row("package", project.package)
    cfg.add_row("modules", ", ".join(project.modules) or "(none)")
    cfg.add_row(
        "sources",
        ", ".join(p.relative_to(project.root).as_posix() for p in project.module_sources()),
    )
    console.print(cfg)

    if project.c_dependencies:
        deps = Table(title="c-dependencies", title_justify="left")
        deps.add_column("name", style="bold cyan")
        deps.add_column("include")
        deps.add_column("lib")
        deps.add_column("libraries")
        for dep in project.c_dependencies:
            deps.add_row(dep.name, dep.include or "-", dep.lib or "-", ", ".join(dep.libraries))
        console.print(deps)

    zig_version = "unknown"
    try:
        if project.vendor_zig:
            proc = uvtool.run(
                project.root,
                ["python", "-m", "ziglang", "version"],
                capture=True,
                no_sync=True,
            )
        else:
            python = builder.ziglang_python(project.vendor_zig)
            proc = uvtool._run([python, "-m", "ziglang", "version"], capture=True)
        if getattr(proc, "stdout", None):
            zig_version = proc.stdout.strip()
    except Exception as exc:  # ziglang not installed / venv missing
        zig_version = f"unavailable ({escape(str(exc))})"
    console.print(f"\n[bold]zig:[/] {zig_version}")

    if project.vendor_zig:
        binary = "the project venv's ziglang"
    else:
        try:
            binary = str(builder.zig_binary())
        except Exception as exc:
            binary = f"unavailable ({exc})"
    console.print(f"[bold]zig binary:[/] {escape(binary)}", soft_wrap=True)


if __name__ == "__main__":  # pragma: no cover
    app()
