# zang

Scaffold and manage **Cython projects** compiled with **zig** and managed by **uv** — no system C compiler required.

`zang` is a standalone Python CLI that creates Cython projects and wires their build to the
[`ziglang`](https://pypi.org/project/ziglang/) wheel as the *only* C/C++ compiler, managing the
project lifecycle through [uv](https://docs.astral.sh/uv/). C/C++ dependencies are local
directories (headers/libraries you already have) copied into the project — no package manager.

## Why zang

- **Zero system compiler.** zig ships as the `ziglang` Python wheel. By default one shared
  `ziglang` install (via `uv tool install`) is reused by every zang project, so `zang new` never
  has to reinstall its ~20,000 bundled toolchain files into a fresh venv. There is nothing to
  install with `apt`/`brew` and no toolchain to configure.
- **uv-managed projects.** Every project is a standard uv project: dependencies, the venv, and
  test/run commands all go through uv. Both `zang build` (dev loop) and plain `uv build` (wheels)
  compile through zig.
- **One `pyproject.toml`.** All deps needed to *compile, build, and ship* the extension live in the
  generated `pyproject.toml`.
- **Free cross-compilation.** Because the compiler is zig, retargeting to another OS/arch is a single
  flag — no extra toolchains.
- **C/C++ deps, your way.** `zang add-c` vendors a C/C++ dependency into the project and registers
  it in `pyproject.toml`. [Conan](https://conan.io) is the default source — `zang` depends on it,
  so `zang add-c fmt/10.2.1` just works, no flag needed — but a local include/lib directory you
  already have (`--include`/`--lib`) or a git repo cloned and built with zig (`--git <url>`) work
  too.
- **Instant `cimport`.** `zang add-c` auto-generates a Cython `.pxd` from the vendored headers
  (via [autopxd2](https://pypi.org/project/autopxd2/), a hard dependency of `zang` itself — no
  separate install step), so a new C dependency is `cimport`-able from a `.pyx` immediately — no
  hand-transcribing declarations to get started.
- **Typed extensions.** Every scaffolded module ships a hand-authored `.pyi` stub next to the
  compiled `.so`/`.pyd`, so IDEs and type checkers see real signatures.

## Requirements

- **Python >= 3.10**
- **uv** (used to create and drive every generated project)

You do **not** need to install zig yourself — it's provided by the `ziglang` wheel. By default
`zang` installs it once via `uv tool install ziglang` and shares that install across every
project; pass `--vendor-zig` to `zang new` to pin `ziglang` as that project's own dev dependency
instead (installed into its own venv, exactly as older zang versions always did).

You also do **not** need to install Conan yourself — it's a hard dependency of `zang` itself
(pulled in alongside `typer`/`rich`/etc. when you `uv tool install zang`), since `zang add-c`
uses it as the default C/C++ dependency source.

You also do **not** need to install autopxd2 yourself — it's a hard dependency of `zang` itself
(pulled in alongside `typer`/`rich`/etc. when you `uv tool install zang`), since `zang add-c`/`zang
gen-stubs` use it to generate `.pxd` stubs.

## Install

```
uv tool install zang
```

Editable/development install from a clone:

```
git clone https://github.com/xess0fd00m/zang
cd zang
uv tool install --editable .
```

## Quickstart

```
zang new demo
cd demo
zang build
uv run python -c "import demo; print(demo.hello())"
```

`zang new` scaffolds a uv-managed project, creates its venv, and syncs dependencies -- which
triggers an immediate editable build, so you know right away the toolchain actually works.
Pass `--no-sync` to just render the files and skip the venv/build for a faster iteration loop;
run `zang build` (or `uv sync`) yourself whenever you're ready. `zang build` cythonizes and
compiles the extension in place with zig, and the import loads the freshly built `demo._core`
extension module.

## Command reference

| Command | What it does | Key flags |
|---------|--------------|-----------|
| `zang new <name>` | Create a new project in `./<name>/`. | `--python 3.10`, `--no-git`, `--no-sync`, `--vendor-zig` |
| `zang build` | Cythonize and compile the extension(s) in place using zig. | `--release` (`-O3`), `--target <zig-triple>` |
| `zang add <pkgs...>` | Add Python dependency(ies) (`uv add`). | `--dev` |
| `zang remove <pkgs...>` | Remove Python dependency(ies) (`uv remove`). | `--dev` |
| `zang add-c [name]` | Vendor a C/C++ dependency into the project: a Conan package (the default -- `zang add-c fmt/10.2.1` needs no flag), a local include (and optionally lib) dir, or a git repo built with zig; also generates a `.pxd`. `name` is inferred from `--git`/`--conan`/`--include` when omitted. | `--name`, `--include`, `--lib`, `--library`, `--conan`, `--conan-option`, `--git`, `--rev`, `--build`, `--target`, `--force` |
| `zang remove-c <name>` | Remove a registered C/C++ dependency and its copied files (including any generated `.pxd`). | `--keep-files` |
| `zang gen-stubs <name>` | (Re)generate a Cython `.pxd` for a registered C dependency's headers. | `--header` |
| `zang run -- <cmd...>` | Run a command inside the project venv (`uv run`). | — |
| `zang test [args...]` | Run the test suite (`uv run pytest`); extra args forwarded to pytest. | — |
| `zang clean` | Remove build artefacts (`build/`, generated `*.c`, `*.so`/`*.pyd`). Never touches `include/`/`lib/`. | — |
| `zang info` | Print the resolved `[tool.zang]` configuration and environment. | — |

## How it works

```
.pyx ──cythonize (setup.py)──▶ .c ──zig cc (CC/LDSHARED env)──▶ .so/.pyd ──▶ import <package>
                                          ▲
                          include_dirs/library_dirs/libraries from [[tool.zang.c-dependencies]]
```

1. **`.pyx → .c`** — the generated `setup.py` runs `cythonize` on each module listed in
   `[tool.zang].modules`, applying `include_dirs`/`library_dirs`/`libraries` resolved directly
   from `[[tool.zang.c-dependencies]]`.
2. **`.c → .so`/`.pyd`** — the build runs under `uv run`, with the four distutils compiler hooks
   pointed at `ziglang`:

   | Var | Value |
   |-----|-------|
   | `CC` | `<python> -m ziglang cc` |
   | `CXX` | `<python> -m ziglang c++` |
   | `LDSHARED` | `<python> -m ziglang cc -shared` |
   | `AR` | `<python> -m ziglang ar` |

   `<python>` is `python` (resolved inside the project's own venv) for a `--vendor-zig` project,
   or an absolute path to the shared `uv tool install ziglang` env otherwise. `CFLAGS` is `-O2` by
   default, `-O3` with `--release`. `uv build` always compiles through its own isolated
   PEP 517 backend shim (`_zang_build.py`, which needs its own `ziglang` build-system dependency
   regardless of the shared/vendored dev-loop choice) so plain `uv build` never touches a system
   compiler either.
3. **import** — the compiled extension lands next to its source as `<package>._core`, alongside a
   hand-authored `_core.pyi` stub, and is importable directly.

A directory is a zang project when its `pyproject.toml` carries a `[tool.zang]` table. `zang`
commands walk up from the current directory to find it.

### Generated project layout

```
<root>/
  pyproject.toml        build-system + [project] + [tool.zang] + [dependency-groups]
  _zang_build.py         PEP 517 backend shim routing `uv build` through zig
  setup.py               reads [tool.zang], cythonizes, applies C-dependency flags
  MANIFEST.in
  .gitignore
  README.md
  include/                headers for C/C++ deps added via `zang add-c`
  lib/                    prebuilt libraries for C/C++ deps added via `zang add-c`
  src/<package>/
    __init__.py           re-exports from ._core
    py.typed              PEP 561 typed-package marker
    _core.pyx             Cython source -> <package>._core
    _core.pyi              hand-authored stub, ships next to the compiled .so/.pyd
  tests/
    test_core.py           demonstrates calling into the compiled extension
```

## Cross-compilation

Pass a zig target triple to retarget the build — no extra toolchain needed:

```
zang build --target aarch64-linux-gnu
```

The triple is appended as `-target <triple>` to the zig `CC`, `CXX`, and `LDSHARED` invocations.

## C/C++ dependencies

`zang add-c` vendors a C/C++ dependency into `include/<name>`/`lib/<name>` and registers it in
`pyproject.toml`, from any of three sources. `name` is optional — omit it and it's inferred from
the source (a git URL's last path segment, a Conan ref's package part, or a local include dir's own
name); pass `--name` to override the inferred value, or as an alternative to typing it positionally.

**A [Conan](https://conan.io) package**, resolved and installed by reference. Conan is `zang`'s
default C/C++ dependency source — it's a hard dependency of `zang` itself, so no separate install
step and no flag is needed, just pass the ref positionally:

```
zang add-c fmt/10.2.1
zang add-c zlib/1.3.1 --conan-option shared=False
zang build
```

`--conan <ref>` still works too (e.g. for scripts that want to be explicit, or when combined with
`--name`):

```
zang add-c --conan fmt/10.2.1
```

Names are inferred as `fmt`/`zlib` here. Conan's own `cpp_info` for the package supplies the linker
library names automatically; pass `--library` to override them. Only the requested package's own
headers/libraries are vendored — a package with transitive Conan dependencies needs each of those
added with its own `add-c <ref>` call.

**A local directory** you already have headers (and optionally a prebuilt library) in:

```
zang add-c --include /path/to/zlib/include --lib /path/to/zlib/lib --library z
zang build
```

`zlib` is inferred from the parent of `include/` here (a directory literally named `include`,
`headers`, etc. carries no identity of its own, so the parent directory's name is used instead).

**A git repository**, cloned and built with zig as the compiler — no system gcc/clang/MSVC, same
guarantee as the Cython extension itself:

```
zang add-c --git https://github.com/example/mylib --rev v1.2.3
zang add-c --git https://github.com/example/oldlib --build configure
zang add-c --git https://github.com/example/headeronly --build plain
zang build
```

`mylib`/`oldlib`/`headeronly` are inferred from each URL here. `--build`, too, is optional and
auto-detected by probing the clone: `CMakeLists.txt` present → `cmake`; else
`configure`/`configure.ac`/`configure.in` present → `configure`; else `plain`. Passing `--build`
explicitly skips detection. `--build cmake` configures, builds, and installs the repo with CMake,
pointed at zig via generated compiler wrapper scripts; if there's no `CMakeLists.txt`, this fails
fast with a message suggesting `--build configure`/`--build plain` rather than a raw CMake error.
`--build configure` does the same for GNU Autotools projects — it runs `./configure` (bootstrapping
it first via `autoreconf -fi` if the repo only ships `configure.ac`/`configure.in`, which needs
`autoreconf` on PATH), then `make`, then `make install`. A project whose own `configure.ac` needs
further tooling, a newer/older toolchain than what's installed, or outright patching (real-world
repro: a project needing `intltool`, then — even after installing that — a gettext macro modern GNU
gettext no longer ships at all) will still fail there, with autoreconf's/configure's/make's own error
plus a generic suggestion: build it manually outside zang and vendor the result with `zang add-c
--include DIR --lib DIR` instead. That's a constraint of the project being built, not something this
recipe tries to diagnose case by case. `--build plain` skips the build step entirely and expects the
repo to already ship `include/`/`lib/` at its root (e.g. a header-only library). `--rev` checks out a
branch/tag/commit; omit it for the repo's default branch.

**Windows:** `--build cmake` works natively (a generated `.bat` wrapper instead of a POSIX shell
script, and CMake's generator forced to `Ninja` since zig cc/ar don't speak the default generator's
MSVC-flavoured conventions). `--build configure` does not — GNU Autotools isn't a native Windows
toolchain — and fails fast with a message pointing at MSYS2/WSL instead of failing partway through.

**Cross-compiling a git dependency:** pass `--target <zig-triple>` (e.g. `x86_64-windows-gnu`,
`aarch64-linux-gnu`) to build the dependency itself for a different target than the host, the same
triple `zang build --target` takes:

```
zang add-c --git https://github.com/example/mylib --target aarch64-linux-gnu
zang build --target aarch64-linux-gnu
```

The triple is baked into the generated compiler wrapper scripts as a fixed `-target` argument (so
every compile/link the build system runs cross-compiles automatically — the archiver wrappers don't
get it, since `zig ar` operates on already-compiled objects and doesn't take a target). The `cmake`
recipe also sets `CMAKE_SYSTEM_NAME`/`CMAKE_SYSTEM_PROCESSOR` so CMake treats it as a genuine
cross-compile; the `configure` recipe passes `--host=<gnu-triple>` via a small built-in table mapping
common zig triples to their GNU Autoconf equivalents (an unmapped target is a clear error, not a
silently wrong guess). `--target` only applies with `--git`, and is meaningless (and rejected) with
`--build plain`, since nothing gets compiled either way. Remember to pass the same triple to
`zang build --target` afterwards — this only cross-compiles the dependency, not the extension.

An inferred name is more likely than a hand-picked one to not match the repo's actual library
output (e.g. a repo named `foo` whose `CMakeLists.txt` says `project(foobar)` installs
`libfoobar.a`) — `add-c` prints a note and assumes `--library <name>` when `--library` is omitted,
but double check it against the real build output for a git dependency before trusting it.

`--include`/`--lib`, `--conan`[`-option`], and `--git`[`--rev`/`--build`] are all mutually exclusive
per dependency. When one of `--include`/`--conan`/`--git` is given, the positional `name` and
`--name` are mutually exclusive (both set the dependency's label). When none of those flags is
given, the positional value plays a different role instead: it's read as a Conan ref, and `--name`
can still be passed alongside it to override the inferred label (`zang add-c fmt/10.2.1 --name
myfmt`). Header-only dependencies can omit `--lib` (local), naturally have no `lib/` output
(Conan), or use `--build plain` with no `lib/` in the repo (git). Remove any kind with `zang
remove-c <name>`.

`add-c` also generates `include/zlib/zlib.pxd` from the vendored headers (via
[autopxd2](https://pypi.org/project/autopxd2/), a hard dependency of `zang` itself — nothing to
install separately), so you can `cimport zlib` from a `.pyx` right away instead of
hand-transcribing declarations:

```cython
cimport zlib

def compress_bound(size_t n):
    return zlib.compressBound(n)
```

Stub generation is a convenience, not core to registering the dependency — if it fails (e.g.
autopxd2 can't parse an unusual header), `add-c` still succeeds and prints a warning; run `zang
gen-stubs <name>` to retry, or after editing a vendored header, to (re)generate it. Pass `--header
<file>` if a dependency ships more than one top-level header and `<name>.h` isn't the right one to
parse.

Only a `.pxd` is generated, not a `.pyi` — a `cdef extern from` declaration isn't callable from
plain Python at all without a hand-written `def`/`cpdef` wrapper in your own `.pyx`, so a `.pyi`
for the raw header would describe an API that doesn't exist at the Python layer. Write your own
wrapper module and hand-authored `.pyi` for it, same as the rest of zang's typed-extension story
below.

autopxd2 prefers its libclang backend for accurate types; without `libclang` installed it falls
back to a legacy `pycparser` backend whose warning is intentionally not suppressed — for headers
that pull in complex system headers (`<stdint.h>` and friends), that fallback can collapse
fixed-width/`size_t` typedefs to plain `ctypedef int`, which is fine for a dependency's own
straightforward declarations but worth double-checking before relying on one of those affected
types directly.

## Why a hand-authored `.pyi` stub

There is no reliable tool today that generates an accurate `.pyi` from a compiled Cython `.so`
(`mypy stubgen`'s runtime introspection misses Cython-specific signatures; Cython's own stub
writer is an unmerged upstream PR). `zang` ships a hand-authored `.pyi` template matching the
example module's API — keep yours in sync with your `.pyx` as you add functions/classes.

## License

MIT
