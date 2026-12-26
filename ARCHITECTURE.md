# zyng architecture

`zyng` is a pure-Python CLI that scaffolds and manages **Cython projects**
compiled with **zig** (via the `ziglang` PyPI module) and managed by **uv**.
The tool itself ships no compiled code.

## Module boundaries (`src/zyng/`)

| Module        | Responsibility                                                                 |
|---------------|--------------------------------------------------------------------------------|
| `cli.py`      | Typer app + one function per command. Wiring only; delegates to the modules below. |
| `project.py`  | Locate project root (walk up to a `pyproject.toml` with `[tool.zyng]`); load/edit `[tool.zyng]` via **tomlkit** (round-trip); `CDependency` schema. |
| `scaffold.py` | Render `templates/*.j2` to disk; name -> package slug normalisation.            |
| `builder.py`  | What `setup.py` needs from outside (`build_env`), shared-vs-vendored `ziglang` resolution, `develop()`, `build_wheel()` and the wheel audit. |
| `uvtool.py`   | Thin `uv ...` wrappers. **Single subprocess choke point** `_run(argv, cwd, env)`. |
| `conan.py`    | Thin `conan ...` wrapper for `add-c`'s default (Conan) backend. `conan` is a hard `[project.dependencies]` entry, always installed alongside `zyng`. Own subprocess choke point `_run(argv, cwd)`, resolving a package's include/lib dirs and linker library names from `conan install --format=json`'s graph output. |
| `gitdep.py`   | `add-c --git` backend: clone a repo, build it with zig via generated CMake or Autotools compiler-wrapper scripts (or skip the build for `--build plain`). Own subprocess choke point `_run(argv, cwd)`. |
| `stubgen.py`  | `add-c`'s automatic (and standalone `zyng gen-stubs`) `.pxd` generation from vendored C headers, via the `autopxd2` CLI. `autopxd2` is a hard `[project.dependencies]` entry, always installed alongside `zyng`. Own subprocess choke point `_run(argv)`. |
| `zigcc.py`    | `zig cc`/`c++` as a drop-in compiler (`zyng-cc` & co.): translates rejected flags, then execs zig. Stdlib only; see "The drop-in compiler shim". |
| `toolexe.py`  | Resolves a hard dependency's console script (`conan`, `autopxd`) as a sibling of `sys.executable` instead of trusting PATH -- see "Resolving hard-dependency executables" below. |
| `templates/`  | Real Jinja2 templates for generated projects (the developer-facing contract).  |

Dependency direction: `cli` -> {`scaffold`, `project`, `builder`, `conan`,
`gitdep`, `stubgen`}; `conan`/`stubgen` -> `toolexe`; all `uv` shell-outs
route through `uvtool._run`, all `conan` shell-outs through `conan._run`, all
`git`/`cmake` shell-outs through `gitdep._run`, all `autopxd` shell-outs
through `stubgen._run`. `builder` depends on `project`; `gitdep` depends on
`builder` (to resolve the same shared-vs-vendored `ziglang` as everything
else); nothing depends on `cli`.
C/C++ dependencies (`zyng add-c`) come from Conan by default (a bare positional
NAME with no other source flag is shorthand for `--conan NAME`, resolved and
installed via the `conan` CLI -- a hard dependency of `zyng` itself, not an
optional external tool), from a local directory (plain vendored files, no
resolver, via `--include`/`--lib`), or from git (`--git <url>`, cloned and
optionally built via the `gitdep` module); see "C-dependency data-flow" below. `.pxd` *generation*
from a dependency's headers is automated regardless of which of the three
backends vendored it (see "Header stub generation" below).

## `[tool.zyng]` schema

Stored in each generated project's `pyproject.toml`. This table is what marks a
directory as a zyng project.

```toml
[tool.zyng]
package = "myproj"          # import package name -> src/<package>/

vendor-zig = false          # true pins a per-project `ziglang` dev dependency
                            #   (zyng init --vendor-zig); false (default) uses
                            #   the ziglang env shared across all zyng projects

[[tool.zyng.c-dependencies]]   # added by `zyng add-c`; zero or more entries
name = "zlib"
include = "include/zlib"       # project-root-relative, copied by add-c
lib = "lib/zlib"               # optional -- omit for header-only deps
libraries = ["z"]
# source omitted => plain local directory, add-c's original --include/--lib behavior

[[tool.zyng.c-dependencies]]    # a dependency fetched by a package-manager backend
name = "fmt"
include = "include/fmt"
lib = "lib/fmt"
libraries = ["fmt"]
source = { kind = "conan", ref = "fmt/10.2.1", options = ["shared=False"] }
```

- `source` is optional and, when present, discriminated by `kind` (`"conan"` or
  `"git"`; see `CDependencySource` in `project.py`). It records where a dependency
  was fetched from so it can be re-fetched or removed correctly -- it does not
  change how `include`/`lib`/`libraries` are consumed at build time.
- The tool reads/writes this table with **tomlkit** (preserves formatting);
  `c-dependencies` is rewritten wholesale as a TOML array-of-tables by
  `project.update_c_dependencies()`.
- The generated `setup.py` reads it with stdlib **tomllib** (read-only) and
  resolves each `c-dependencies` entry directly into `Extension(include_dirs=,
  library_dirs=, libraries=)` -- no environment-variable bridge.
- `vendor-zig` is read once into `Project.vendor_zig` and drives
  `builder.ziglang_python()` -- see below.

## Generated project layout

See "Your project" in the README. `setup.py` is the only build file, on the standard
`setuptools.build_meta` backend. zyng itself cannot be the backend: the PyPI name `zyng` belongs to an
unrelated project, so `requires = ["zyng"]` would run a stranger's code.

## Shared vs. vendored `ziglang` (`builder.ziglang_python`)

`ziglang`'s wheel bundles the whole zig toolchain (compiler, full stdlib
sources, libc headers for every target) -- ~20,000 files. Installing that into
a brand-new per-project venv on every `zyng init` is slow
regardless of uv's package cache (verified: cache-hot installs still cost
~13s on Windows, dominated by NTFS/AV overhead per file, vs. ~0.6s for the
same sync without `ziglang`) -- see issue #32.

By default (`vendor-zig = false`), `zyng` installs `ziglang` **once**, shared
across every project, via `uv tool install` (idempotent -- a no-op after the
first time). `builder.ziglang_python(vendor_zig)` resolves the python
invocation used to build CC/CXX/AR:

- **shared** (default): an absolute path to the shared tool env's
  interpreter (`uv tool dir`/`ziglang/{Scripts,bin}/python`), installing it
  first if missing. Backslashes are normalised to forward slashes before
  embedding it in CC/CXX/AR (see below).
- **vendored** (`zyng init --vendor-zig`): bare `"python"`, resolved by `uv
  run` inside the project's own venv, which then needs `ziglang` in its
  `[dependency-groups].dev` (added by the template when `vendor-zig = true`).

## The build (`setup.py.j2`, `builder.py`)

The generated `setup.py` owns the whole compiler setup, so `zyng develop`, `zyng build`, `uv build`
and `pip install` compile identically. It only takes these variables, set by `builder.build_env()`:

| Variable | Meaning |
|---|---|
| `ZYNG_ZIG` | Path of the zig binary. Without it, `setup.py` uses the `ziglang` package from `[build-system].requires` |
| `ZYNG_TARGET_ARCH` | CPU architecture to cross-build for (Linux only) |
| `CFLAGS` | Appended to `-O2 -DNDEBUG`; also used for C++ unless `CXXFLAGS` is set |
| `CXXFLAGS` | The same, for C++ modules only |

Decisions, each one the fix for a failure that was reproduced:

- **Always an explicit target** (`x86_64-linux-gnu.2.28`). A bare `zig cc` compiles for the build
  machine's CPU and glibc, giving wheels that crash or fail to load elsewhere. The wheel gets the
  matching `manylinux`/`musllinux` tag, and `builder.audit_wheel()` verifies that claim.
- **macOS 11.0 as the minimum**, unless `MACOSX_DEPLOYMENT_TARGET` says otherwise, for the same reason.
- **Python's own flags are blanked.** They are often gcc-only (`-flto=auto`), and setuptools appends to
  them instead of replacing them.
- **`compiler = unix` everywhere.** On Windows setuptools would otherwise look for MSVC and ignore `CC`.
  `MS_WIN64` is defined there because `pyconfig.h` detects 64-bit only under MSVC.
- **Quoted zig path with forward slashes**, because setuptools splits `CC` like a shell.
- **Everything needed goes in `Extension.depends`**, which is how headers, libraries and `.pyx` files
  reach the sdist without a `MANIFEST.in`.
- **`python-preference = "only-managed"`** in `[tool.uv]`: system Pythons often lack `Python.h`.

`builder.develop()` compiles in place through `uv run --no-sync`; `test` and `run` call it first and put
`src/` on `PYTHONPATH`, which avoids a slow isolated build on every edit. `builder.build_wheel()` builds in
a temporary directory and moves files to `dist/` only if every wheel passes the audit.

## The drop-in compiler shim (`zigcc.py`)

`translate(argv, tool)` is a pure function: it rewrites or drops the flags `zig cc` rejects, then
prepends defaults (`-mcpu=baseline` when no CPU or target is chosen, `-fno-sanitize=undefined`
when no `-fsanitize=` is given). Linker arguments are filtered as one stream across `-Wl,` and
`-Xlinker`, because an option and its value may arrive separately. The process around it handles
the environment (`ZYNG_TARGET`), `@file` response files (replaced by a translated temp file only
if needed), `-print-multiarch`, and finding zig. It runs once per compiled file, so it imports
only the standard library. The wrappers for git and Conan
dependencies go through it. A project's own `setup.py` does not need it, since it sets every flag itself.

## Resolving hard-dependency executables (`toolexe.py`)

A hard `[project.dependencies]` entry that ships its own console script (e.g.
`conan`) is installed into the *same* venv as `zyng` -- but that venv's own
`bin`/`Scripts` isn't necessarily on the user's PATH. Concretely: `uv tool
install zyng` creates an isolated venv for zyng and publishes only zyng's own
entry point to `~/.local/bin`; `conan`'s console script lands as a sibling
inside that isolated venv's `bin/` (e.g.
`~/.local/share/uv/tools/zyng/bin/conan`) and is invisible to a plain
`subprocess.run(["conan", ...])`, which only sees the *caller's* PATH.
Verified live: `zyng add-c zlib/1.3.1` failed with "conan not found on PATH"
immediately after a fresh `uv tool install zyng --force`, even though
`ls ~/.local/share/uv/tools/zyng/bin/` showed `conan` sitting right there.

`toolexe.resolve(name)` sidesteps PATH entirely: it resolves `name` as a
sibling of `sys.executable` (every console script for the *currently running*
interpreter's venv lives alongside its own `python`, whether that venv is a
`uv tool install` isolate or a project's own `.venv` where PATH already
happened to cover it), falling back to the bare name -- today's PATH-lookup
behavior -- if no such sibling exists (e.g. running from an unpackaged source
checkout). Both `conan.py` (`CONAN = toolexe.resolve("conan")`) and
`stubgen.py` (`AUTOPXD = toolexe.resolve("autopxd")`) call this once at
import time; any future hard-dependency wrapper should do the same rather
than hand-rolling its own PATH assumption.

## C-dependency data-flow

```
zyng add-c [NAME] --include DIR [--lib DIR] [--library LIB]...
    -> NAME inferred from DIR's basename if omitted (falls back to the parent
       dir when DIR is a generic name like include/headers/inc -- ".../zlib/
       include" -> "zlib"); --name NAME is an explicit override
    -> copies DIR(s) into include/<name>, lib/<name>
    -> project.update_c_dependencies() appends [[tool.zyng.c-dependencies]]
       (no `source` -- plain local directory)

zyng add-c <ref> [--conan-option OPT]... [--library LIB]...  (equivalently: --conan <ref>)
    -> a bare positional with no --include/--conan/--git is shorthand for
       --conan <ref> -- resolved before any other flag validation, so the
       positional is then consumed as the ref (not a --name-equivalent label);
       --name still works alongside it to override the inferred label
    -> NAME inferred from <ref>'s package part if omitted (e.g. "fmt" from
       "fmt/10.2.1"); --name NAME is an explicit override
    -> conan.install(ref, options, tmp_deploy_dir): `conan install --requires=<ref>
       --deployer=full_deploy --format=json`, resolves include/lib dirs + linker
       library names straight from the reported package's cpp_info (paths are
       already rewritten by full_deploy to point at the deployed copy)
    -> copies resolved include/lib dir(s) into include/<name>, lib/<name>
    -> project.update_c_dependencies() appends [[tool.zyng.c-dependencies]]
       with source = { kind = "conan", ref = ..., options = [...] }

zyng add-c [NAME] --git URL [--rev REV] [--build cmake|configure|plain] [--target TRIPLE] [--library LIB]...
    -> NAME inferred from URL's last path segment if omitted (trailing .git
       stripped, e.g. "libdbf" from ".../quentindemetz/libdbf"); --name NAME
       is an explicit override
    -> gitdep.fetch_and_build(project, url, rev, build, ..., target=TRIPLE):
         git clone URL, `git checkout REV` if given
         --build omitted: auto-detected by probing the clone --
           CMakeLists.txt present -> cmake; else configure/configure.ac/
           configure.in present -> configure; else plain
         --build configure on Windows (explicit or auto-detected): rejected
           with a clear error pointing at MSYS2/WSL (GNU Autotools isn't a
           native Windows toolchain) instead of failing partway through
         --build cmake: fails fast if there's no CMakeLists.txt
           (suggests --build configure/plain instead of a raw CMake error),
           else generates zigcc/zigcxx wrapper scripts for the compilers (POSIX
           shell setting ZYNG_ZIG/ZYNG_TARGET then `exec <sys.executable> -m
           zyng.zigcc <tool> "$@"` on Linux/macOS; a `.bat` file with `%*`
           on Windows -- CMAKE_<LANG>_COMPILER must be a single executable,
           hence the wrapper either way) plus a separate zigar wrapper *without*
           a target (zig ar packs already-compiled objects and doesn't accept
           a target triple), then `cmake -S -B -DCMAKE_C_COMPILER=...
           -DCMAKE_AR=...` (plus `-DCMAKE_SYSTEM_NAME=`/`-DCMAKE_SYSTEM_PROCESSOR=`
           when `--target` is given, so CMake treats it as a genuine
           cross-compile and skips TRY_RUN checks; plus `-G Ninja` on Windows,
           since the default generator expects an MSVC-flavoured compiler),
           `cmake --build`, `cmake --install` to a scratch prefix
         --build configure: bootstraps `configure` via `autoreconf -fi` first
           if only `configure.ac`/`configure.in` exists (a raw git checkout
           usually hasn't run autotools yet; a released tarball usually has),
           generates zigcc/zigcxx wrapper scripts plus separate zigar/zigranlib
           wrappers without `-target` (Autotools' static-archive convention
           needs RANLIB separately from AR -- `zig` exposes it as `python -m
           ziglang ranlib`), then `./configure --prefix=... --enable-static
           --disable-shared CC=... CXX=... AR=... RANLIB=...
           [--host=GNU-TRIPLE]`, `make`, `make install` (`--host=` only when
           `--target` is given, translated from the zig triple via a small
           explicit table -- an unmapped target is a clear error, not a
           silently wrong guess); any failure in these bootstrap/build steps
           gets a generic "build it manually and vendor with add-c --include/
           --lib instead" suggestion appended (see `_MANUAL_BUILD_HINT`)
         --build plain: no build step, expects the checkout to already ship
           include/ and lib/ at its root (--target is meaningless here since
           nothing gets compiled -- rejected as an error)
    -> copies resolved include/lib dir(s) into include/<name>, lib/<name>
    -> project.update_c_dependencies() appends [[tool.zyng.c-dependencies]]
       with source = { kind = "git", url = ..., rev = ..., build = <recipe actually used> }

All three backends then:
    -> stubgen.generate(): generates include/<name>/<name>.pxd (warns, does
       not fail add-c, if generation fails -- e.g. autopxd2 can't parse an
       unusual header -- see "Header stub generation" below)

.pyx ──cythonize (setup.py, include_dirs/library_dirs/libraries + include_path
       from [[tool.zyng.c-dependencies]])──▶ .c ──zig cc (CC/LDSHARED env)──▶ .so/.pyd
```

`NAME` (positional) and `--name` are mutually exclusive ways to set the same
value -- passing both is an error even if they agree. When neither is given,
the inferred name still has to pass the same `_NAME_RE` validation as an
explicit one; an inferred name that isn't a valid identifier (or collides with
an existing dependency without `--force`) is reported the same way, telling
the caller to pass `--name` to disambiguate.

There is no resolver step at *build* time either way: `setup.py` reads the
vendored paths straight out of `pyproject.toml`, regardless of which backend
populated `include/<name>`/`lib/<name>`. `source` only matters to `add-c`
itself (and future re-fetch/lockfile tooling) -- once a dependency is vendored,
Conan-, git-, and local-sourced entries look identical to the build.

The Conan backend vendors the package and everything it depends on. On Linux and
Windows it passes generated profiles (`conan._write_zig_profiles`) that build with
the `zigcc.py` shim and libc++: ConanCenter's binaries use libstdc++ or MSVC, which
zig's output cannot be combined with. macOS already uses libc++, so Conan's default
profile works there.

The git backend's zig wrapper scripts resolve the same shared-vs-vendored
`ziglang` as the rest of zyng via `builder.ziglang_python(project.vendor_zig)`:
a vendored project's bare `"python"` only resolves inside `uv run` (it needs
that project's own venv), so it is run as `uv run --project <root>
--no-sync python`. The `ar`/`ranlib` wrappers embed that invocation (`-m
ziglang <tool>`); for the compiler wrappers it is run once, at generation time,
to find the zig binary they hand to `zyng.zigcc` as `ZYNG_ZIG`.

`--build cmake` works natively on Windows (`.bat` wrapper + forced `Ninja`
generator, see above); `--build configure` doesn't and says so up front rather
than failing confusingly partway through -- GNU Autotools (autoreconf/
configure/make) isn't a native Windows toolchain, and shimming that
realistically means depending on MSYS2 or WSL, which undercuts zig's
zero-system-toolchain pitch. CI vendors and imports real
libraries on Windows, macOS and Linux (`tests/integration`).

`--library` still has to be supplied (or defaults to `<name>`, same heuristic
as the local-directory path) for the git backend -- unlike Conan, neither a
raw CMake install nor a raw `make install` reports linker names, so there is
no `cpp_info` equivalent to read them from. That default is more likely to be
wrong now that `<name>` is often *inferred* from the URL rather than chosen by
the caller to match the project's actual library output (e.g. a repo named
`foo` whose `CMakeLists.txt` declares `project(foobar)` installs `libfoobar.a`,
not `libfoo.a`) -- the printed note when no `--library` is given is the
mitigation, not a fix; supply `--library` explicitly whenever the two names
might not match.

The `configure` recipe's `autoreconf -fi` bootstrap only goes as far as
`autoreconf` itself needs. A real-world repro escalated through *two* separate
missing-tooling failures in sequence -- first `intltool` (an obsolete
`AC_PROG_INTLTOOL` macro), then, after installing that, a `gettext` macro
(`AM_GNU_GETTEXT_VERSION`) that modern GNU gettext has apparently dropped
entirely -- which is why `_run_configure_step` doesn't try to string-match and
special-case any particular missing tool (an earlier version of this recipe
did exactly that for `intltool` specifically, and the very next failure in the
same real repro proved it doesn't generalize). Instead, any failure in the
bootstrap/build steps gets one generic, tool-agnostic suggestion appended
(`_MANUAL_BUILD_HINT`): build the dependency manually outside zyng and vendor
the result with `add-c --include`/`--lib` instead of continuing to retry
`--build configure`. That's a constraint of the project being built, not
something this recipe can diagnose or paper over case by case; it's judged by
whether it handles a project that ships a working `configure` or bootstraps
cleanly with just autoconf/automake/libtool on PATH, which covers the common
case.

## Cross-compiling a git dependency (`--target`)

`zyng build --target <triple>` already cross-compiles the Cython extension
itself (zig is a cross-compiler by construction -- `setup.py` just
appends `-target <triple>` to `CC`/`CXX`/`LDSHARED`). But a C dependency
vendored via `add-c --git` used to always be built for the host, regardless of
what `--target` a later `zyng build` used -- linking a host-built static
library into a cross-compiled extension fails with a mismatched object format.
`add-c --git --target <triple>` closes that gap for the git backend
specifically (Conan cross-compilation would need a real Conan cross-build
profile, a materially bigger design piece, and remains host-only):

- The triple is set as `ZYNG_TARGET` inside the generated **compiler** wrapper
  scripts (`zigcc`/`zigcxx`), which `zyng.zigcc` turns into `-target <triple>`
  when the build system passes none -- every invocation the build system makes through
  them cross-compiles automatically, with no per-build-system flag needed for
  that part. The **archiver** wrappers (`zigar`/`zigranlib`) are written
  separately, without the target -- `zig ar` operates on already-compiled
  objects and rejects `-target` outright (verified: passing it made `zig ar`
  print its own usage/help instead of running, which broke the `cmake`
  recipe's archive step until this was split out).
- `cmake` recipe: also sets `CMAKE_SYSTEM_NAME`/`CMAKE_SYSTEM_PROCESSOR`,
  derived from the triple's OS/arch components -- this is what puts CMake in
  genuine cross-compiling mode (`CMAKE_CROSSCOMPILING=TRUE`), skipping
  `TRY_RUN` checks that would otherwise try to execute a target-arch binary on
  the host.
- `configure` recipe: passes `--host=<gnu-triple>`, autotools' standard
  cross-compile flag. zig's `<arch>-<os>-<abi>` triples don't match GNU
  Autoconf's `<arch>-<vendor>-<os>[-<abi>]` convention, so this goes through a
  small explicit table (`_AUTOCONF_HOST_TRIPLES`) covering the common targets
  (`x86_64-windows-gnu` -> `x86_64-w64-mingw32`, etc.) rather than attempting a
  general zig-triple -> GNU-triple translator; a target outside the table is a
  clear "don't know the --host triple for X" error, not a silently wrong guess
  that fails deep inside `config.sub`.
- `--target` + `--build plain` is a clear error (nothing gets compiled, so a
  target is meaningless) rather than a silently ignored flag.
- `add-c` doesn't validate that `--target` matches whatever `zyng build
  --target` is later invoked with -- it just prints a note reminding the
  caller to pass the same triple there too. No `[tool.zyng]` bookkeeping
  tracks which triple a dependency was built for.

Verified for real (not just hermetic unit tests): a real local CMake project
and a real minimal Autotools project, each cross-compiled from this x86_64
Linux dev host to `aarch64-linux-gnu` via `add-c --git --target
aarch64-linux-gnu` (both `--build cmake` and `--build configure`), with the
resulting `.a`'s object file confirmed via `file` to be genuine `ELF 64-bit ...
ARM aarch64` code, not host x86_64.

## Header stub generation (`stubgen.py`, `zyng gen-stubs`)

`add-c` (and standalone `zyng gen-stubs <name> [--header FILE]`, for
regenerating after a header changes) generates `include/<name>/<name>.pxd`
from a dependency's vendored headers via the `autopxd2` CLI -- a hard
`[project.dependencies]` entry of zyng itself, always installed alongside it
(unlike `conan`/`git`/`cmake`, which stay external tools the `add-c` backends
that need them shell out to), so a project's own `.pyx` can `cimport <name>`
immediately with no separate install step.

Three things worth recording about how this landed, each verified rather than
assumed:

- **Output location needed a build-system fix.** `<name>.pxd` lives inside
  `include/<name>/`, alongside the vendored headers, rather than under
  `src/<package>/`. That directory is already an `Extension.include_dirs`
  entry for this dependency -- but `include_dirs` only reaches the *C
  compiler's* `-I` flags, not Cython's separate `cimport`/`.pxd` search path
  (confirmed empirically: a `cimport` failed with `'<name>.pxd' not found`
  until `setup.py.j2`'s `cythonize()` call was given `include_path=
  include_dirs` explicitly -- it previously called `cythonize(extensions,
  language_level="3")` with no `include_path` at all). With that fix, no
  further wiring is needed: the same list already assembled for
  `include_dirs` doubles as the cimport search path.
- **No `.pyi` is generated**, despite the tracking issue asking for "both
  `.pxd` and `.pyi`" -- a `cdef extern from` declaration in a `.pxd` isn't
  Python-callable at all without a hand-written `def`/`cpdef` wrapper `.pyx`,
  whose API surface zyng has no way to predict. A `.pyi` for the raw header
  would describe a Python API that doesn't exist. The hand-authored `.pyi`
  convention below is unaffected -- it still applies to whatever wrapper
  module you write on top of the generated `.pxd`.
- **No new `[tool.zyng]` bookkeeping for "has generated stubs".** Because the
  `.pxd` lives inside `include/<name>/`, `zyng remove-c`'s existing
  `rmtree(include/<name>)` already cleans it up; tracking it separately would
  be redundant.
- **autopxd2's own `autopxd.stubs.*` imports needed vendoring in.** For any
  header that transitively touches a handful of system headers (e.g.
  `<stdarg.h>` for `va_list` -- zlib's own headers pull this in via
  `<stdio.h>`'s `gz*printf`; not zlib-specific, most real-world C libraries
  hit at least one of these), autopxd2 auto-imports a small helper `.pxd`
  from its own bundled `autopxd.stubs` package. That package is only
  importable from *zyng's own* environment, never a generated project's --
  cimporting the generated `.pxd` as-is from the project it was generated
  into failed with `'autopxd/stubs/stdarg.pxd' not found` (confirmed against
  a real `zyng add-c zlib/1.3.1` + `cimport zlib`). `stubgen.generate()` now
  rewrites `from autopxd.stubs.X cimport ...` to `from _autopxd_stubs.X
  cimport ...` and copies just the referenced stub file(s) into
  `include/<name>/_autopxd_stubs/` -- already on the project's Cython
  `include_path`, so no `setup.py.j2` change was needed this time, unlike the
  output-location fix above.

`autopxd2` prefers a libclang backend for accurate types; without `libclang`
installed it falls back to a legacy `pycparser` backend, whose warning
(`stubgen._run` deliberately does not capture/suppress `autopxd`'s stderr) can
matter: verified against a real `/usr/include/zlib.h`, the pycparser fallback
collapses fixed-width and `size_t` typedefs pulled in transitively from
`<stdint.h>` to plain `ctypedef int` -- correct for a dependency's own
straightforward declarations, but a real fidelity gap for anything relying on
one of those affected types directly.

## Stub (`.pyi`) generation

Cython has no reliable built-in `.pyi` emission for `.pyx -> .so` builds (the
upstream `PyiWriter` PR is unmerged), and `mypy stubgen`'s runtime introspection
of a compiled extension is unreliable for Cython signatures. `zyng` instead
ships a hand-authored `.pyi` template (`module.pyi.j2`) matching the example
`.pyx`'s public API. Packaging wires `package_data` so the `.pyi`
(and the `py.typed` marker) ship next to the compiled extension in both the
in-place dev build and any built wheel -- no extra build step copies it.
