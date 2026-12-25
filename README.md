<img alt="Zyng Logo" height=500 src="https://raw.githubusercontent.com/xess0fd00m/zyng/refs/heads/main/logo.png">

# zyng

Scaffold and manage **Cython projects** compiled with **zig** and managed by **uv** — no system C compiler required.

`zyng` creates a Cython project, compiles it with the [`ziglang`](https://pypi.org/project/ziglang/)
wheel, and builds and publishes its wheels.

## Why zyng

- **No system compiler.** zig comes from the `ziglang` Python wheel and compiles everything: your
  extension, git dependencies and, except on macOS, Conan packages. One copy is shared by all projects.
- **Wheels you can publish.** They run on any CPU of their architecture, on glibc 2.28+ or macOS
  11+. Linux wheels are checked with `auditwheel` before they reach `dist/`.
- **Little boilerplate.** A project is a `pyproject.toml`, one `setup.py` you don't need to edit,
  and your code. Every `.pyx` is found and compiled automatically.
- **C/C++ libraries in one command.** `zyng add-c fmt/10.2.1` fetches, builds and wires up a
  library and generates a `.pxd`, so you can `cimport` it right away.

## Requirements

[uv](https://docs.astral.sh/uv/) and Python >= 3.10. zig, Conan and autopxd2 are installed for you.
`zyng add-c --git` also needs git, and CMake or Autotools depending on the library.

## Install

```
uv tool install git+https://github.com/xess0fd00m/zyng
```

> **Do not run `uv tool install zyng`.** The PyPI package called `zyng` is an unrelated project by
> someone else. For the same reason, use `uvx --from git+https://github.com/xess0fd00m/zyng zyng ...`
> to run it without installing.

From a clone, for development: `uv tool install --editable .`

## Quickstart

```
zyng init demo      # a working demo project, compiled and ready to import
cd demo
zyng test           # recompile what changed, then run pytest
zyng build          # wheel + sdist in dist/
zyng publish        # upload them to PyPI, after asking
```

The command is `zyng ...`, not `uv zyng ...`: uv has no plugin commands.

## Commands

| Command | What it does | Key flags |
|---------|--------------|-----------|
| `zyng init [name]` | Create a demo project in `./<name>/`, or in the current directory. | `--python`, `--no-git`, `--no-sync`, `--vendor-zig` |
| `zyng test [args...]` | Compile in place, then run pytest. | any pytest argument |
| `zyng run -- <cmd...>` | Compile in place, then run a command in the project's venv. | `--no-build` |
| `zyng develop` | Only compile in place, next to the sources. | `--release` (`-O3`) |
| `zyng build` | Build an optimised wheel and the sdist into `dist/`. | `--python 3.13` (repeatable), `--target`, `--no-sdist`, `--debug` |
| `zyng publish` | Upload the current version from `dist/` with `uv publish`. | `--dry-run`, `--index`, `--publish-url`, `--yes` |
| `zyng add <pkgs...>` / `remove` | Add or remove Python dependencies. `add numpy` also enables `cimport numpy`. | `--dev` |
| `zyng add-c [ref]` | Add a C/C++ library, see [below](#cc-dependencies). | `--git`, `--cmake-option`, `--conan-option`, `--include`, `--lib`, `--library`, `--name`, `--force` |
| `zyng remove-c <name>` | Remove a C/C++ library and its files. | `--keep-files` |
| `zyng gen-stubs <name>` | Regenerate a library's `.pxd`. | `--header` |
| `zyng clean` | Remove build artefacts. | |
| `zyng info` | Show the resolved configuration. | |

`zyng publish` leaves credentials to uv: set `UV_PUBLISH_TOKEN`, or use trusted publishing in CI.

## Your project

```
<root>/
  pyproject.toml        metadata + [tool.zyng]
  setup.py              compiles with zig; no need to edit it
  src/<package>/
    __init__.py         re-exports from ._core
    _core.pyx           Cython source -> <package>._core
    _core.pyi           type stub, shipped in the wheel
    py.typed
  tests/test_core.py
  include/  lib/        C/C++ libraries added with `zyng add-c`
```

Add a module by adding a `.pyx` anywhere under `src/<package>/`. Module-specific settings go at the
top of the `.pyx`, using Cython's own directives:

```cython
# distutils: language = c++
# distutils: sources = src/demo/fast.cc
# distutils: extra_compile_args = -std=c++20
```

Optional settings in `[tool.zyng]`:

| Key | Meaning |
|---|---|
| `glibc = "2.28"` | Oldest glibc that Linux wheels run on |
| `py-modules = ["fast"]` | Compile `src/<package>/fast.py` (Cython's pure-Python mode) |
| `vendor-zig = true` | Take `ziglang` from the project's own dev dependencies |

`uv build` and `pip install` also compile with zig. They skip two things `zyng build` adds: `-O3`
instead of `-O2`, and the `auditwheel` check.

### Projects created by an older zyng

`zyng` stops with instructions when it finds the old `setup.py`. `zyng build` used to compile in
place; that is now `zyng develop`.

## Cross-compilation

```
zyng build --target aarch64-linux-gnu
```

On Linux you can build x86_64 and aarch64 Linux wheels from either. The result is checked by
`auditwheel` but cannot be run on your machine, so test it on the real thing. Windows and macOS wheels
must be built on those systems, because they need that platform's Python headers. A project with
`add-c` libraries cannot be cross-built, because those are compiled for your machine.

For the same reason, an sdist with `add-c` libraries only installs on the platform it was made on.
Publish wheels for every platform you support.

## Using zig as a drop-in cc

`zig cc` rejects flags that real builds pass (distro `CFLAGS` with `-flto=auto`, the
`-Wl,--exclude-libs,ALL` of uv-managed Pythons, ...). zyng ships wrappers that translate them:

```
CC=zyng-cc CXX=zyng-cxx AR=zyng-ar RANLIB=zyng-ranlib <your build command>
```

Unlike plain `zig cc`, they build for a baseline CPU unless you pass `-march`/`-mcpu`/`-target`,
and don't add undefined-behaviour traps unless you ask with `-fsanitize=`.

| Variable | Effect |
|---|---|
| `ZYNG_TARGET` | zig target triple, used when the command has no `-target` |
| `ZYNG_ZIG` | path to the zig binary (default: the `ziglang` package, then `uv tool install ziglang`) |
| `ZYNG_CC_VERBOSE=1` | print the final zig command |

**OpenMP is not supported out of the box:** zig ships no `omp.h`, `libomp` or `libgomp`. The flags
are passed on unchanged, so you get an error rather than a silently serial program. A `-shared`
link with `-fopenmp` can even succeed and then fail when the library is loaded.

## C/C++ dependencies

`zyng add-c` vendors a C/C++ dependency into `include/<name>`/`lib/<name>` and registers it in
`pyproject.toml`, from any of three sources. `name` is optional — omit it and it's inferred from
the source (a git URL's last path segment, a Conan ref's package part, or a local include dir's own
name); pass `--name` to override the inferred value, or as an alternative to typing it positionally.

**A [Conan](https://conan.io) package**, resolved and installed by reference. Conan is `zyng`'s
default C/C++ dependency source — it's a hard dependency of `zyng` itself, so no separate install
step and no flag is needed, just pass the ref positionally:

```
zyng add-c fmt/10.2.1
zyng add-c zlib/1.3.1 --conan-option shared=False
zyng develop
```

`--conan <ref>` still works too (e.g. for scripts that want to be explicit, or when combined with
`--name`):

```
zyng add-c --conan fmt/10.2.1
```

Names are inferred as `fmt`/`zlib` here. Conan's own `cpp_info` for the package supplies the linker
library names automatically; pass `--library` to override them. Libraries the package depends on are
vendored with it.

On Linux and Windows, Conan compiles packages with zig instead of downloading ConanCenter's binaries,
which were built with another compiler and C++ library and do not work with zig's. The first `add-c`
of a package is therefore slower; Conan caches the result. On macOS Conan uses Apple's clang, so there
you need the Xcode command line tools. On Windows, packages that build with Autotools (such as
`libjpeg`) fail.

**A local directory** you already have headers (and optionally a prebuilt library) in:

```
zyng add-c --include /path/to/zlib/include --lib /path/to/zlib/lib --library z
zyng develop
```

`zlib` is inferred from the parent of `include/` here (a directory literally named `include`,
`headers`, etc. carries no identity of its own, so the parent directory's name is used instead).

**A git repository**, cloned and built with zig as the compiler — no system gcc/clang/MSVC, same
guarantee as the Cython extension itself:

```
zyng add-c --git https://github.com/example/mylib --rev v1.2.3
zyng add-c --git https://github.com/example/oldlib --build configure
zyng add-c --git https://github.com/example/headeronly --build plain
zyng develop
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
plus a generic suggestion: build it manually outside zyng and vendor the result with `zyng add-c
--include DIR --lib DIR` instead. That's a constraint of the project being built, not something this
recipe tries to diagnose case by case. `--build plain` skips the build step entirely and expects the
repo to already ship `include/`/`lib/` at its root (e.g. a header-only library). `--rev` checks out a
branch/tag/commit; omit it for the repo's default branch.

Set a library's CMake variables with `--cmake-option`, for instance to skip its tests:
`zyng add-c --git https://github.com/DaveGamble/cJSON --cmake-option ENABLE_CJSON_TEST=OFF`.

**Windows:** `--build cmake` works natively (a generated `.bat` wrapper instead of a POSIX shell
script, and CMake's generator forced to `Ninja` since zig cc/ar don't speak the default generator's
MSVC-flavoured conventions). `--build configure` does not — GNU Autotools isn't a native Windows
toolchain — and fails fast with a message pointing at MSYS2/WSL instead of failing partway through.

**Cross-compiling a git dependency:** pass `--target <zig-triple>` (e.g. `x86_64-windows-gnu`,
`aarch64-linux-gnu`) to build the dependency itself for a different target than the host, the same
triple `zyng build --target` takes:

```
zyng add-c --git https://github.com/example/mylib --target aarch64-linux-gnu
zyng build --target aarch64-linux-gnu
```

The triple is baked into the generated compiler wrapper scripts as `ZYNG_TARGET` (so
every compile/link the build system runs cross-compiles automatically — the archiver wrappers don't
get it, since `zig ar` operates on already-compiled objects and doesn't take a target). The `cmake`
recipe also sets `CMAKE_SYSTEM_NAME`/`CMAKE_SYSTEM_PROCESSOR` so CMake treats it as a genuine
cross-compile; the `configure` recipe passes `--host=<gnu-triple>` via a small built-in table mapping
common zig triples to their GNU Autoconf equivalents (an unmapped target is a clear error, not a
silently wrong guess). `--target` only applies with `--git`, and is meaningless (and rejected) with
`--build plain`, since nothing gets compiled either way. Remember to pass the same triple to
`zyng build --target` afterwards — this only cross-compiles the dependency, not the extension.

An inferred name is more likely than a hand-picked one to not match the repo's actual library
output (e.g. a repo named `foo` whose `CMakeLists.txt` says `project(foobar)` installs
`libfoobar.a`) — `add-c` prints a note and assumes `--library <name>` when `--library` is omitted,
but double check it against the real build output for a git dependency before trusting it.

`--include`/`--lib`, `--conan`[`-option`], and `--git`[`--rev`/`--build`] are all mutually exclusive
per dependency. When one of `--include`/`--conan`/`--git` is given, the positional `name` and
`--name` are mutually exclusive (both set the dependency's label). When none of those flags is
given, the positional value plays a different role instead: it's read as a Conan ref, and `--name`
can still be passed alongside it to override the inferred label (`zyng add-c fmt/10.2.1 --name
myfmt`). Header-only dependencies can omit `--lib` (local), naturally have no `lib/` output
(Conan), or use `--build plain` with no `lib/` in the repo (git). Remove any kind with `zyng
remove-c <name>`.

`add-c` also generates `include/zlib/zlib.pxd` from the vendored headers (via
[autopxd2](https://pypi.org/project/autopxd2/), a hard dependency of `zyng` itself — nothing to
install separately), so you can `cimport zlib` from a `.pyx` right away instead of
hand-transcribing declarations:

```cython
cimport zlib

def compress_bound(size_t n):
    return zlib.compressBound(n)
```

Stub generation is a convenience, not core to registering the dependency — if it fails (e.g.
autopxd2 can't parse an unusual header), `add-c` still succeeds and prints a warning; run `zyng
gen-stubs <name>` to retry, or after editing a vendored header, to (re)generate it. Pass `--header
<file>` if a dependency ships more than one top-level header and `<name>.h` isn't the right one to
parse.

Only a `.pxd` is generated, not a `.pyi` — a `cdef extern from` declaration isn't callable from
plain Python at all without a hand-written `def`/`cpdef` wrapper in your own `.pyx`, so a `.pyi`
for the raw header would describe an API that doesn't exist at the Python layer. Write your own
wrapper module and hand-authored `.pyi` for it, same as the rest of zyng's typed-extension story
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
writer is an unmerged upstream PR). `zyng` ships a hand-authored `.pyi` template matching the
example module's API — keep yours in sync with your `.pyx` as you add functions/classes.

## License

MIT
