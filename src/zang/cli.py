"""Command-line interface for ``zang`` (Typer application).

This module defines the Typer ``app`` and one function per sub-command. The
command *signatures* (arguments, options, defaults, and command names) are the
frozen contract: downstream implementers fill in the bodies but MUST NOT change
the signatures.

Command map (CLI name -> function):
    new        -> new          create a new project in a new directory
    init       -> init         initialise a project in the current directory
    build      -> build        compile the Cython extension(s) via zig
    add        -> add          add a Python dependency (uv add)
    remove     -> remove       remove a Python dependency (uv remove)
    add-c      -> add_c        add a Conan C/C++ requirement
    remove-c   -> remove_c     remove a Conan C/C++ requirement
    add-git    -> add_git      add a git repo as a C/C++ dependency
    remove-git -> remove_git   remove a git C/C++ dependency
    run        -> run          run a command inside the project venv (uv run)
    test       -> test         run the project test suite (pytest)
    clean      -> clean        remove build artefacts
    info       -> info         print resolved project configuration
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from zang import autopxd, builder, conan, gitdeps, scaffold, uvtool
from zang.project import Project, find_root

app = typer.Typer(
    name="zang",
    help="Scaffold and manage Cython projects compiled with zig and managed by uv.",
    add_completion=False,
    invoke_without_command=True,
)

console = Console()
err_console = Console(stderr=True)


@app.callback(invoke_without_command=True)
def _main(ctx: typer.Context) -> None:
    """Print help and exit cleanly when no sub-command is given."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit(0)


def _load_project() -> Project:
    """Locate and load the current zang project, or exit cleanly."""
    try:
        return Project.find()
    except FileNotFoundError as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


def _scaffold_and_setup(
    root: Path, name: str, python: str, no_git: bool
) -> None:
    """Render the project, create the venv, sync deps, and init git."""
    scaffold.render_project(root, name=name, python=python)
    console.print(f"  scaffolded [bold]{name}[/] into [cyan]{root}[/]")

    uvtool.venv(root, python=python)
    # uv sync editable-installs the project, which compiles the Cython
    # extension. Route that compile through zig (env passes through uv's build
    # isolation) so scaffolding never touches the system C compiler.
    uvtool.sync(root, dev=True, env=builder.zig_env())
    console.print("  created venv and synced dependencies")

    if not no_git:
        if shutil.which("git"):
            uvtool._run(["git", "init", "-q"], cwd=root)
            console.print("  initialised git repository")
        else:
            err_console.print(
                "[yellow]warning:[/] git not found on PATH; skipping 'git init'"
            )


@app.command()
def new(
    name: str = typer.Argument(..., help="Project name; also the new directory name."),
    python: str = typer.Option(
        "3.11",
        "--python",
        help="Minimum Python version for the generated project (requires-python).",
    ),
    no_git: bool = typer.Option(
        False,
        "--no-git",
        help="Do not run 'git init' in the new project.",
    ),
) -> None:
    """Create a new Cython project in a new directory ``./<name>/``."""
    root = Path.cwd() / name
    if root.exists() and any(root.iterdir()):
        err_console.print(
            f"[bold red]Error:[/] destination [cyan]{root}[/] already exists "
            "and is not empty."
        )
        raise typer.Exit(1)
    root.mkdir(parents=True, exist_ok=True)
    try:
        _scaffold_and_setup(root, name, python, no_git)
    except Exception as exc:  # pragma: no cover - surfaced to the user
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print(f"[bold green]Created[/] project [bold]{name}[/].")


@app.command()
def init(
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Project name; defaults to the current directory name.",
    ),
    python: str = typer.Option(
        "3.11",
        "--python",
        help="Minimum Python version for the generated project (requires-python).",
    ),
    no_git: bool = typer.Option(
        False,
        "--no-git",
        help="Do not run 'git init' in the current directory.",
    ),
) -> None:
    """Initialise a Cython project in the current directory."""
    root = Path.cwd()
    project_name = name or root.name
    if (root / "pyproject.toml").exists():
        err_console.print(
            "[bold red]Error:[/] a pyproject.toml already exists here; refusing "
            "to overwrite. Use a new directory with 'zang new'."
        )
        raise typer.Exit(1)
    try:
        _scaffold_and_setup(root, project_name, python, no_git)
    except Exception as exc:  # pragma: no cover - surfaced to the user
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print(f"[bold green]Initialised[/] project [bold]{project_name}[/].")


@app.command()
def build(
    release: bool = typer.Option(
        False,
        "--release",
        help="Build optimised (-O3) instead of the default (-O2).",
    ),
    target: Optional[str] = typer.Option(
        None,
        "--target",
        help="Cross-compile to this zig target triple (e.g. aarch64-linux-gnu).",
    ),
) -> None:
    """Compile the project's Cython extension(s) in-place using zig."""
    project = _load_project()
    if project.c_dependencies:
        console.print("Resolving C/C++ dependencies via Conan...")
        try:
            conan.install(project)
        except Exception as exc:
            err_console.print(f"[bold red]Conan install failed:[/] {escape(str(exc))}")
            raise typer.Exit(1)
    if gitdeps.load_git_deps(project):
        console.print("Resolving git C/C++ dependencies...")
        try:
            gitdeps.install(project)
        except Exception as exc:
            err_console.print(f"[bold red]Git dep install failed:[/] {escape(str(exc))}")
            raise typer.Exit(1)
    mode = "release (-O3)" if release else "debug (-O2)"
    tgt = f" for target [cyan]{target}[/]" if target else ""
    console.print(f"Building [bold]{project.package}[/] ({mode}){tgt}...")
    try:
        builder.build(project, release=release, target=target)
    except Exception as exc:
        err_console.print(f"[bold red]Build failed:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print("[bold green]Build complete.[/]")


@app.command()
def dist(
    release: bool = typer.Option(
        False,
        "--release",
        help="Build optimised (-O3) instead of the default (-O2).",
    ),
    target: Optional[str] = typer.Option(
        None,
        "--target",
        help="Cross-compile to this zig target triple (e.g. aarch64-linux-gnu).",
    ),
    sdist: bool = typer.Option(
        True,
        "--sdist/--no-sdist",
        help="Build the source distribution.",
    ),
    wheel: bool = typer.Option(
        True,
        "--wheel/--no-wheel",
        help="Build the wheel.",
    ),
) -> None:
    """Build a redistributable sdist and/or wheel, compiled with zig.

    Unlike a plain ``uv build`` (which uses the system C compiler), this wraps
    ``uv build`` with the zig compiler environment so the wheel is built
    hermetically through ``ziglang``.
    """
    if not sdist and not wheel:
        err_console.print("[bold red]Error:[/] nothing to build (--no-sdist and --no-wheel).")
        raise typer.Exit(1)
    project = _load_project()
    if project.c_dependencies:
        console.print("Resolving C/C++ dependencies via Conan...")
        try:
            conan.install(project)
        except Exception as exc:
            err_console.print(f"[bold red]Conan install failed:[/] {escape(str(exc))}")
            raise typer.Exit(1)
    if gitdeps.load_git_deps(project):
        console.print("Resolving git C/C++ dependencies...")
        try:
            gitdeps.install(project)
        except Exception as exc:
            err_console.print(f"[bold red]Git dep install failed:[/] {escape(str(exc))}")
            raise typer.Exit(1)
    artifacts = " + ".join(
        [a for a, on in (("sdist", sdist), ("wheel", wheel)) if on]
    )
    mode = "release (-O3)" if release else "debug (-O2)"
    tgt = f" for target [cyan]{target}[/]" if target else ""
    console.print(
        f"Packaging [bold]{project.package}[/] ({artifacts}, {mode}){tgt} with zig..."
    )
    try:
        builder.dist(project, release=release, target=target, sdist=sdist, wheel=wheel)
    except Exception as exc:
        err_console.print(f"[bold red]Packaging failed:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print("[bold green]Distribution built in[/] dist/.")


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
    git_urls = [p for p in packages if gitdeps.is_valid_git_url(p)]
    if git_urls:
        for url in git_urls:
            err_console.print(
                f"[bold red]Error:[/] {escape(repr(url))} looks like a git repository.\n"
                "Use [cyan]zang add-git <url>[/] to add a C/C++ git dependency."
            )
        raise typer.Exit(1)
    project = _load_project()
    try:
        uvtool.add(project.root, packages, dev=dev)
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
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)


@app.command("add-c")
def add_c(
    libs: List[str] = typer.Argument(
        ..., help="Conan reference(s) to require, e.g. 'zlib/1.3.1'."
    ),
    no_autopxd: bool = typer.Option(
        False,
        "--no-autopxd",
        help="Skip automatic .pxd generation even if autopxd is available.",
    ),
) -> None:
    """Add Conan C/C++ requirement(s) to ``pyproject.toml`` and re-resolve flags."""
    project = _load_project()
    invalid = [lib for lib in libs if not conan.is_valid_reference(lib)]
    if invalid:
        err_console.print(
            f"[bold red]Error:[/] invalid Conan reference(s): {', '.join(invalid)}.\n"
            "Use the form [cyan]name/version[@user/channel][/], e.g. [cyan]zlib/1.3.1[/]."
        )
        raise typer.Exit(1)
    snapshot = conan.read_c_deps(project)
    try:
        conan.add_requires(project, libs)
        console.print(f"Added Conan requirement(s): {', '.join(libs)}")
        console.print("Resolving C/C++ dependencies via Conan (building with zig)...")
        flags = conan.install(project)
    except Exception as exc:
        conan.write_c_deps(project, snapshot)
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        err_console.print("[yellow]Reverted pyproject.toml; no changes were kept.[/]")
        raise typer.Exit(1)
    console.print("[bold green]Resolved C/C++ flags.[/]")
    if not no_autopxd and not autopxd.is_available():
        console.print(
            "[dim]Tip: install [cyan]autopxd2[/] ([cyan]pip install autopxd2[/]) "
            "to auto-generate .pxd declarations.[/]"
        )
    if not no_autopxd and autopxd.is_available():
        for lib in libs:
            lib_name = autopxd._lib_name(lib)
            try:
                pxd = autopxd.generate(project, lib_name, flags.include_dirs)
            except autopxd.AutopxdError as exc:
                err_console.print(
                    f"[yellow]autopxd failed on [cyan]{exc.header.name}[/].[/]\n"
                    f"{exc.stderr.strip()}\n"
                    "Hint: install libclang-dev (or llvm) so autopxd can parse complex headers."
                )
                continue
            if pxd:
                console.print(f"Generated [cyan]{pxd.relative_to(project.root)}[/] — review and commit.")
            else:
                console.print(
                    f"[yellow]autopxd:[/] could not identify a primary header for "
                    f"[cyan]{lib_name}[/]; run [cyan]autopxd <header.h>[/] manually."
                )


@app.command("remove-c")
def remove_c(
    libs: List[str] = typer.Argument(
        ..., help="Conan reference(s) to remove from the requirements."
    ),
) -> None:
    """Remove Conan C/C++ requirement(s) from ``pyproject.toml`` and re-resolve flags."""
    project = _load_project()
    try:
        conan.remove_requires(project, libs)
        console.print(f"Removed Conan requirement(s): {', '.join(libs)}")
        conan.install(project)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print("[bold green]Re-resolved C/C++ flags.[/]")


@app.command("add-git")
def add_git(
    url: str = typer.Argument(..., help="Git repository URL to add as a C/C++ dependency."),
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Local name for the dependency (default: derived from the URL basename).",
    ),
    tag: Optional[str] = typer.Option(
        None,
        "--tag",
        help="Git tag to check out (e.g. 'v1.3.1').",
    ),
    ref: Optional[str] = typer.Option(
        None,
        "--ref",
        help="Git branch or commit to check out (e.g. 'main'). Ignored when --tag is given.",
    ),
    no_autopxd: bool = typer.Option(
        False,
        "--no-autopxd",
        help="Skip automatic .pxd generation even if autopxd is available.",
    ),
) -> None:
    """Add a git repository as a C/C++ dependency and build it with zig.

    The repository is cloned into ``.zang/git/<name>/src/``. CMake projects are
    built and installed to ``.zang/git/<name>/install/``; all other repos are
    treated as header-only and their ``include/`` dir (or root) is added to the
    include search path.

    Flags are written to ``.zang/git/flags.json`` and merged into the zig
    compile environment on the next ``zang build``.
    """
    if not gitdeps.is_valid_git_url(url):
        err_console.print(
            f"[bold red]Error:[/] {escape(repr(url))} does not look like a git URL.\n"
            "Use https://, git://, ssh://, or git@host:path forms."
        )
        raise typer.Exit(1)

    dep_name = name or gitdeps.name_from_url(url)
    project = _load_project()

    existing = {d.name for d in gitdeps.load_git_deps(project)}
    if dep_name in existing:
        err_console.print(
            f"[bold red]Error:[/] a git dependency named [cyan]{dep_name}[/] already exists. "
            "Remove it first with 'zang remove-git'."
        )
        raise typer.Exit(1)

    dep = gitdeps.GitDep(name=dep_name, url=url, tag=tag, ref=ref)
    snapshot = project.pyproject_path.read_text(encoding="utf-8")
    try:
        gitdeps.add_git_dep(project, dep)
        console.print(f"Added git dependency [bold]{dep_name}[/] ({url})")
        console.print("Cloning and building (this may take a while)...")
        flags = gitdeps.install(project)
    except Exception as exc:
        project.pyproject_path.write_text(snapshot, encoding="utf-8")
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        err_console.print("[yellow]Reverted pyproject.toml; no changes were kept.[/]")
        raise typer.Exit(1)
    console.print("[bold green]Git dependency ready.[/]")
    if not no_autopxd and not autopxd.is_available():
        console.print(
            "[dim]Tip: install [cyan]autopxd2[/] ([cyan]pip install autopxd2[/]) "
            "to auto-generate .pxd declarations.[/]"
        )
    if not no_autopxd and autopxd.is_available():
        try:
            pxd = autopxd.generate(project, dep_name, flags.include_dirs)
        except autopxd.AutopxdError as exc:
            err_console.print(
                f"[yellow]autopxd failed on [cyan]{exc.header.name}[/].[/]\n"
                f"{exc.stderr.strip().splitlines()[-1] if exc.stderr.strip() else ''}\n"
                "Hint: install libclang-dev (or llvm) so autopxd can parse complex headers."
            )
        else:
            if pxd:
                console.print(f"Generated [cyan]{pxd.relative_to(project.root)}[/] — review and commit.")
            else:
                console.print(
                    f"[yellow]autopxd:[/] could not identify a primary header for "
                    f"[cyan]{dep_name}[/]; run [cyan]autopxd <header.h>[/] manually."
                )


@app.command("remove-git")
def remove_git(
    name: str = typer.Argument(..., help="Name of the git dependency to remove."),
) -> None:
    """Remove a git C/C++ dependency and delete its build artefacts."""
    project = _load_project()
    try:
        found = gitdeps.remove_git_dep(project, name)
    except Exception as exc:
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    if not found:
        err_console.print(
            f"[bold red]Error:[/] no git dependency named [cyan]{name}[/] found."
        )
        raise typer.Exit(1)
    console.print(f"[bold green]Removed[/] git dependency [bold]{name}[/].")


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def run(
    ctx: typer.Context,
    args: Optional[List[str]] = typer.Argument(
        None, help="Command and arguments to run inside the project venv."
    ),
) -> None:
    """Run a command inside the project's uv venv (delegates to ``uv run``)."""
    project = _load_project()
    # Collect args from the explicit argument plus any extra/unknown options.
    cmd: List[str] = list(args or [])
    cmd += list(ctx.args)
    if not cmd:
        err_console.print("[bold red]Error:[/] no command given to run.")
        raise typer.Exit(1)
    try:
        uvtool.run(project.root, cmd)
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
    """Run the project's test suite (``uv run pytest``)."""
    project = _load_project()
    # Collect the explicit positional args plus any unknown options (e.g. -k).
    extra: List[str] = list(args or [])
    extra += list(ctx.args)
    cmd: List[str] = ["pytest", *extra]
    try:
        uvtool.run(project.root, cmd)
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
    """Remove build artefacts (build/, generated *.c, *.so/*.pyd, .zang/)."""
    project = _load_project()
    root = project.root
    removed: List[str] = []

    def _rm(path: Path) -> None:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(str(path.relative_to(root)))
        elif path.exists():
            path.unlink()
            removed.append(str(path.relative_to(root)))

    # build/ directory and the tool work dir
    _rm(root / "build")
    _rm(project.zang_dir)

    # Cython-generated C sources next to each .pyx
    src_dir = project.src_dir
    if src_dir.is_dir():
        for pyx in src_dir.glob("*.pyx"):
            _rm(pyx.with_suffix(".c"))

    # Compiled extensions anywhere under src/
    src_parent = root / "src"
    for pattern in ("**/*.so", "**/*.pyd"):
        for ext in src_parent.glob(pattern):
            _rm(ext)

    if removed:
        console.print("[bold green]Cleaned:[/] " + ", ".join(sorted(removed)))
    else:
        console.print("Nothing to clean.")


@app.command()
def info() -> None:
    """Print the resolved ``[tool.zang]`` configuration and environment."""
    project = _load_project()

    # Project configuration table.
    cfg = Table(title="zang project", show_header=False, title_justify="left")
    cfg.add_column("key", style="bold cyan")
    cfg.add_column("value")
    cfg.add_row("root", str(project.root))
    cfg.add_row("package", project.package)
    cfg.add_row("modules", ", ".join(project.modules) or "(none)")
    cfg.add_row("c-dependencies", ", ".join(project.c_dependencies) or "(none)")
    cfg.add_row(
        "sources",
        ", ".join(str(p.relative_to(project.root)) for p in project.module_sources()),
    )
    console.print(cfg)

    # Detected zig version (best-effort, inside the project venv).
    zig_version = "unknown"
    try:
        proc = uvtool.run(
            project.root, ["python", "-m", "ziglang", "version"], capture=True
        )
        if getattr(proc, "stdout", None):
            zig_version = proc.stdout.strip()
    except Exception as exc:  # ziglang not installed / venv missing
        zig_version = f"unavailable ({escape(str(exc))})"
    console.print(f"\n[bold]zig:[/] {zig_version}")

    # Compiler wiring (what the build subprocess will see).
    env = builder.zig_env()
    wiring = Table(title="compiler wiring", show_header=False, title_justify="left")
    wiring.add_column("var", style="bold cyan")
    wiring.add_column("value")
    for key in ("CC", "CXX", "LDSHARED", "AR", "CFLAGS"):
        wiring.add_row(key, env[key])
    console.print(wiring)


if __name__ == "__main__":  # pragma: no cover
    app()
