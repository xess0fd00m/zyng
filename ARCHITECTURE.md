# zang architecture

`zang` is a pure-Python CLI that scaffolds and manages **Cython projects**
compiled with **zig** (via the `ziglang` PyPI module) and managed by **uv**.
The tool itself ships no compiled code.

## Module boundaries (`src/zang/`)

| Module        | Responsibility                                                                 |
|---------------|--------------------------------------------------------------------------------|
| `cli.py`      | Typer app + one function per command. Wiring only; delegates to the modules below. |
| `project.py`  | Locate project root (walk up to a `pyproject.toml` with `[tool.zang]`); load/edit `[tool.zang]` via **tomlkit** (round-trip); `CDependency` schema. |
| `scaffold.py` | Render `templates/*.j2` to disk; name -> package slug normalisation.            |
| `builder.py`  | The zig compiler env contract (`zig_env`) + `build()` orchestration.            |
| `uvtool.py`   | Thin `uv ...` wrappers. **Single subprocess choke point** `_run(argv, cwd, env)`. |
| `templates/`  | Real Jinja2 templates for generated projects (the developer-facing contract).  |

Dependency direction: `cli` -> {`scaffold`, `project`, `builder`}; all shell-outs
route through `uvtool._run`. `builder` depends on `project`; nothing depends on
`cli`. There is intentionally no package-manager integration (no Conan, no git
dependency building) -- C/C++ dependencies are plain local directories.

## `[tool.zang]` schema

Stored in each generated project's `pyproject.toml`. This table is what marks a
directory as a zang project.

```toml
[tool.zang]
package = "myproj"          # import package name -> src/<package>/
modules = ["_core"]         # Cython modules; <m> -> src/<package>/<m>.pyx
                            #   compiled to extension <package>.<m>

[[tool.zang.c-dependencies]]   # added by `zang add-c`; zero or more entries
name = "zlib"
include = "include/zlib"       # project-root-relative, copied by add-c
lib = "lib/zlib"               # optional -- omit for header-only deps
libraries = ["z"]
```

- The tool reads/writes this table with **tomlkit** (preserves formatting);
  `c-dependencies` is rewritten wholesale as a TOML array-of-tables by
  `project.update_c_dependencies()`.
- The generated `setup.py` reads it with stdlib **tomllib** (read-only) and
  resolves each `c-dependencies` entry directly into `Extension(include_dirs=,
  library_dirs=, libraries=)` -- no environment-variable bridge.

## Generated project layout

```
<root>/
  pyproject.toml        build-system + [project] + [tool.zang] + [dependency-groups]
  _zang_build.py        PEP 517 backend shim: forces CC/CXX/LDSHARED/AR to zig
                         before delegating to setuptools.build_meta (`uv build` path)
  setup.py              reads [tool.zang], cythonizes, applies c-dependencies flags
  MANIFEST.in
  .gitignore
  README.md
  include/               headers for deps added via `zang add-c`
  lib/                   prebuilt libraries for deps added via `zang add-c`
  src/<package>/
    __init__.py          re-exports from ._core
    py.typed              PEP 561 typed-package marker
    _core.pyx             Cython source -> <package>._core
    _core.pyi              hand-authored stub, ships next to the compiled .so/.pyd
  tests/
    test_core.py          demonstrates calling into the compiled extension
```

Build-system requirements in the generated `pyproject.toml`:
`["setuptools>=74.1", "cython>=3.1", "ziglang>=0.13"]`, backend `_zang_build`
(local, `backend-path = ["."]`). Cython >= 3.1 is required for Python 3.14
support.

## zig compiler env contract (`builder.zig_env`)

`zig_env(target=None, release=False)` returns env overrides merged onto
`os.environ` for the `setup.py build_ext` subprocess. It points distutils' four
compiler hooks at the `ziglang` module:

| Var        | Value                                                |
|------------|------------------------------------------------------|
| `CC`       | `python -m ziglang cc`                               |
| `CXX`      | `python -m ziglang c++`                              |
| `LDSHARED` | `python -m ziglang cc -shared`                       |
| `AR`       | `python -m ziglang ar`                               |
| `CFLAGS`   | `-O3` when `release` else `-O2`                      |

- `python` is **bare** (not the tool's `sys.executable`): the build runs under
  `uv run`, where `python` is the project venv interpreter carrying the
  `ziglang` dev dependency.
- **Cross-compilation:** when `target` is set, `-target <triple>` is appended to
  `CC`, `CXX`, and `LDSHARED`.
- **macOS caveat:** distutils' default `LDSHARED` on macOS uses
  `-bundle -undefined dynamic_lookup`, not `-shared`. Because we override
  `LDSHARED` wholesale, the macOS override must carry `-undefined
  dynamic_lookup` so extension symbols resolve lazily against the host
  interpreter (`sys.platform == "darwin"` branch).

The same env is used for both build paths:
- **Dev loop** (`zang build`): `cli.build` -> `builder.compile_env` (a thin
  pass-through to `zig_env`) -> `uvtool.run(["python", "setup.py", "build_ext",
  "--inplace"], env=...)`.
- **Wheels** (`uv build`): `_zang_build.py`, declared as the project's PEP 517
  backend, sets the same four env vars before delegating every hook to
  `setuptools.build_meta` -- so `uv build` compiles through zig with no
  `zang`-specific command needed.

## C-dependency data-flow

```
zang add-c <name> --include DIR [--lib DIR] [--library LIB]...
    -> copies DIR(s) into include/<name>, lib/<name>
    -> project.update_c_dependencies() appends [[tool.zang.c-dependencies]]

.pyx ──cythonize (setup.py, include_dirs/library_dirs/libraries from
       [[tool.zang.c-dependencies]])──▶ .c ──zig cc (CC/LDSHARED env)──▶ .so/.pyd
```

There is no external resolver step: `setup.py` reads the paths straight out of
`pyproject.toml` at build time.

## Stub (`.pyi`) generation

Cython has no reliable built-in `.pyi` emission for `.pyx -> .so` builds (the
upstream `PyiWriter` PR is unmerged), and `mypy stubgen`'s runtime introspection
of a compiled extension is unreliable for Cython signatures. `zang` instead
ships a hand-authored `.pyi` template (`module.pyi.j2`) matching the example
`.pyx`'s public API. Packaging wires `package_data`/`MANIFEST.in` so the `.pyi`
(and the `py.typed` marker) ship next to the compiled extension in both the
in-place dev build and any built wheel -- no extra build step copies it.
