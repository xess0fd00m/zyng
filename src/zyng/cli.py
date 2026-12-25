"""Command-line interface for ``zyng`` (Typer application).

Command map (CLI name -> function):
    new        -> new          create a new project in a new directory
    build      -> build        compile the Cython extension(s) via zig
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

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from zyng import builder, conan, gitdep, scaffold, stubgen, uvtool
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
    """Render the project, optionally create the venv, sync deps, and init git."""
    scaffold.render_project(root, name=name, python=python, vendor_zig=vendor_zig)
    console.print(f"  scaffolded [bold]{name}[/] into [cyan]{root}[/]")

    if no_sync:
        console.print(
            "  skipped venv/sync (--no-sync); run [cyan]zyng build[/] or "
            "[cyan]uv sync[/] when ready"
        )
    else:
        uvtool.venv(root, python=python)
        # Sync build/dev dependencies (cython, ziglang if vendored, ...)
        # without also installing/building the scaffolded project itself: uv
        # shows normal, visible per-package download progress for this step,
        # whereas installing the project would route through uv's PEP 517
        # build path, which captures a custom backend's output and only
        # surfaces it on failure -- hiding both the download progress and
        # zig's compile behind one static spinner.
        zig_env = builder.zig_env(python=builder.ziglang_python(vendor_zig))
        uvtool.sync(root, dev=True, no_install_project=True, env=zig_env)
        deps = "cython, ziglang" if vendor_zig else "cython"
        console.print(f"  installed build dependencies ({deps})")

        # Compile the extension ourselves via a plain subprocess instead, so
        # zig's actual compile commands stream live rather than staying
        # hidden inside uv's captured build step.
        project = Project.load(root)
        builder.build(project)
        console.print("  compiled the extension via zig")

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
    no_sync: bool = typer.Option(
        False,
        "--no-sync",
        help="Only render project files; skip 'uv venv'/'uv sync' (no immediate build).",
    ),
    vendor_zig: bool = typer.Option(
        False,
        "--vendor-zig",
        help=(
            "Pin 'ziglang' as this project's own dev dependency instead of using "
            "the zig install shared across all zyng projects."
        ),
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
        _scaffold_and_setup(root, name, python, no_git, no_sync, vendor_zig)
    except Exception as exc:  # pragma: no cover - surfaced to the user
        err_console.print(f"[bold red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print(f"[bold green]Created[/] project [bold]{name}[/].")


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
        "--git, e.g. 'x86_64-windows-gnu'). Pass the same triple to 'zyng build --target' "
        "so the extension itself is compiled for it too.",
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
            console.print(
                f"[yellow]note:[/] built for target '{git_target}' -- run "
                f"[cyan]zyng build --target {git_target}[/] too, so the extension itself is "
                "compiled for the same target."
            )
        source = CDependencySource(kind="git", url=git_url, rev=git_rev, build=result.build_recipe)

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
        include=str(dest_include.relative_to(project.root)),
        lib=str(dest_lib.relative_to(project.root)) if has_lib else None,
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

    # Stub generation is a convenience, not core to registering the
    # dependency (which already succeeded above) -- autopxd2 can still fail
    # to parse an oddball header even though it's a hard zyng dependency, so
    # that shouldn't undo the successful add-c; a warning, not an Exit(1).
    try:
        stub = stubgen.generate(dest_include, name)
        console.print(f"  generated [cyan]{stub.relative_to(project.root)}[/] ('cimport {name}' from a .pyx)")
    except RuntimeError as exc:
        err_console.print(
            f"[yellow]warning:[/] could not generate stubs for '{name}': {escape(str(exc))}. "
            f"Run 'zyng gen-stubs {name}' manually to retry."
        )

    console.print("Run [cyan]zyng build[/] to pick it up.")


@app.command("gen-stubs")
def gen_stubs(
    name: str = typer.Argument(..., help="Name of a registered C dependency to generate a .pxd for."),
    header: Optional[str] = typer.Option(
        None,
        "--header",
        help="Header filename (relative to include/<name>) to parse; defaults to <name>.h, "
        "or the sole top-level .h file if unambiguous.",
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

    include_dir = project.root / dep.include
    header_path = (include_dir / header) if header is not None else None
    try:
        output = stubgen.generate(include_dir, name, header_path)
    except RuntimeError as exc:
        err_console.print(f"[bold red]Error generating stubs:[/] {escape(str(exc))}")
        raise typer.Exit(1)

    console.print(f"[bold green]Generated[/] {output.relative_to(project.root)}")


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
    """Remove build artefacts (build/, generated *.c, *.so/*.pyd)."""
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

    _rm(root / "build")

    src_dir = project.src_dir
    if src_dir.is_dir():
        for pyx in src_dir.glob("*.pyx"):
            _rm(pyx.with_suffix(".c"))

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
    """Print the resolved ``[tool.zyng]`` configuration and environment."""
    project = _load_project()

    cfg = Table(title="zyng project", show_header=False, title_justify="left")
    cfg.add_column("key", style="bold cyan")
    cfg.add_column("value")
    cfg.add_row("root", str(project.root))
    cfg.add_row("package", project.package)
    cfg.add_row("modules", ", ".join(project.modules) or "(none)")
    cfg.add_row(
        "sources",
        ", ".join(str(p.relative_to(project.root)) for p in project.module_sources()),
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
                project.root, ["python", "-m", "ziglang", "version"], capture=True
            )
        else:
            python = builder.ziglang_python(project.vendor_zig)
            proc = uvtool._run([python, "-m", "ziglang", "version"], capture=True)
        if getattr(proc, "stdout", None):
            zig_version = proc.stdout.strip()
    except Exception as exc:  # ziglang not installed / venv missing
        zig_version = f"unavailable ({escape(str(exc))})"
    console.print(f"\n[bold]zig:[/] {zig_version}")

    env = builder.compile_env(project)
    wiring = Table(title="compiler wiring", show_header=False, title_justify="left")
    wiring.add_column("var", style="bold cyan")
    wiring.add_column("value")
    for key in ("CC", "CXX", "LDSHARED", "AR", "CFLAGS"):
        wiring.add_row(key, env[key])
    console.print(wiring)


if __name__ == "__main__":  # pragma: no cover
    app()
