# zang architecture

`zang` is a pure-Python CLI that scaffolds and manages **Cython projects**
compiled with **zig** (via the `ziglang` PyPI module) and managed by **uv**.
The tool itself ships no compiled code.

## Module boundaries (`src/zang/`)

| Module        | Responsibility                                                                 |
|---------------|--------------------------------------------------------------------------------|
| `cli.py`      | Typer app + one function per command. Wiring only; delegates to the modules below. |
| `project.py`  | Locate project root (walk up to a `pyproject.toml` with `[tool.zang]`); load/edit `[tool.zang]` via **tomlkit** (round-trip). |
| `scaffold.py` | Render `templates/*.j2` to disk; name -> package slug normalisation.            |
| `builder.py`  | The zig compiler env contract (`zig_env`) + `build()` orchestration.            |
| `uvtool.py`   | Thin `uv ...` wrappers. **Single subprocess choke point** `_run(argv, cwd, env)`. |
| `conan.py`    | Opt-in Conan 2.x integration; resolves C/C++ deps into `Flags`.                |
| `templates/`  | Real Jinja2 templates for generated projects (the developer-facing contract).  |

Dependency direction: `cli` -> {`scaffold`, `project`, `builder`, `conan`}; all
shell-outs route through `uvtool._run`. `builder` and `conan` depend on
`project`; nothing depends on `cli`.

## `[tool.zang]` schema

Stored in each generated project's `pyproject.toml`. This table is what marks a
directory as a zang project.

```toml
[tool.zang]
package = "myproj"          # import package name -> src/<package>/
modules = ["_core"]         # Cython modules; <m> -> src/<package>/<m>.pyx
                            #   compiled to extension <package>.<m>
with_c  = false             # whether Conan C/C++ deps are enabled
```

- The tool reads/writes this table with **tomlkit** (preserves formatting).
- The generated `setup.py` reads it with stdlib **tomllib** (read-only).

## Generated project layout

```
<root>/
  pyproject.toml        build-system + [project] + [tool.zang] + [dependency-groups]
  setup.py              reads [tool.zang], cythonizes, applies ZANG_* flags
  conanfile.txt         (only when with_c) Conan [requires]
  .gitignore
  README.md
  src/<package>/
    __init__.py         re-exports from ._core
    _core.pyx           Cython source -> <package>._core
  .zang/                tool work dir (gitignored): Conan output, flags.json
```

Build-system requirements in the generated `pyproject.toml`:
`["setuptools>=74.1", "cython>=3.1", "ziglang>=0.13"]`, backend
`setuptools.build_meta`. Cython >= 3.1 is required for Python 3.14 support.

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

`ZANG_*` flag variables are **not** set here -- they come from Conan (below) and
are layered on by `cli.build`.

## Conan -> `ZANG_*` contract

When `with_c` is enabled, `conan.install(project)` runs:

```
conan install . --output-folder=.zang/conan --build=missing --format=json
```

parses `cpp_info` from the JSON graph into a `Flags` dataclass
(`include_dirs` / `library_dirs` / `libraries`), and caches it to
`.zang/conan/flags.json`. `cli.build` loads those flags and exports them to the
build subprocess (each `os.pathsep`-joined):

| `Flags` field   | Env var             | -> `Extension` kwarg |
|-----------------|---------------------|----------------------|
| `include_dirs`  | `ZANG_INCLUDE_DIRS` | `include_dirs`       |
| `library_dirs`  | `ZANG_LIBRARY_DIRS` | `library_dirs`       |
| `libraries`     | `ZANG_LIBRARIES`    | `libraries`          |

The generated `setup.py` reads the env vars and applies them to each
`Extension`. Conan is a per-project dev dependency, bootstrapped on first use via
`uv add --dev conan` + `conan profile detect`.

## Build data-flow

```
.pyx ──cythonize (setup.py)──▶ .c ──zig cc (CC/LDSHARED env)──▶ .so/.pyd ──▶ import <package>._core
                                          ▲
                          ZANG_* (Conan flags) when with_c
```

Command path for `zang build`:
`cli.build` -> `conan.load_flags` (if `with_c`) -> `builder.zig_env` merged with
`ZANG_*` -> `uvtool.run(["python", "setup.py", "build_ext", "--inplace"], env=...)`.
