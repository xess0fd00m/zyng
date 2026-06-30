<picture align="center">
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/xess0fd00m/zang/refs/heads/main/logo.png">
  <img alt="Pandas Logo" src="https://pandas.pydata.org/static/img/pandas.svg" width=500>
</picture>

--------------------------------

# zang

Scaffold and manage **Cython projects** compiled with **zig** and managed by **uv** — no system C compiler required.

`zang` is a standalone Python CLI that creates Cython projects, wires their build to the
[`ziglang`](https://pypi.org/project/ziglang/) wheel as a drop-in C/C++ compiler, and manages
the project lifecycle through [uv](https://docs.astral.sh/uv/). Optional C/C++ dependencies are
handled by [Conan 2.x](https://conan.io/).

## Why zang

- **Zero system compiler.** zig ships as the `ziglang` Python wheel and is pulled into every
  generated project. There is nothing to install with `apt`/`brew` and no toolchain to configure.
- **uv-managed projects.** Every project is a standard uv project: dependencies, the venv, and
  test/run commands all go through uv.
- **One `pyproject.toml`.** All deps needed to *compile, build, and ship* the extension live in the
  generated `pyproject.toml`.
- **Free cross-compilation.** Because the compiler is zig, retargeting to another OS/arch is a single
  flag — no extra toolchains.
- **Optional C/C++ deps.** Turn on Conan to pull native libraries (e.g. `zlib`) whose include and
  library directories flow automatically into the build.

## Requirements

- **Python >= 3.10**
- **uv** (used to create and drive every generated project)

You do **not** need to install zig or Conan yourself:

- **zig** is provided by the `ziglang` wheel, declared in each generated project and pulled in by uv.
- **Conan** is auto-bootstrapped per-project on first use (only when C/C++ deps are enabled), via
  `uv add --dev conan` + `conan profile detect`.

## Install

```
uv tool install zang
```

Editable/development install from a clone:

```
git clone https://github.com/zang/zang
cd zang
uv tool install --editable .
```

## Quickstart

```
zang new demo
cd demo
zang build
uv run python -c "import demo._core; print(demo._core.hello())"
```

`zang new` scaffolds a uv-managed project, `zang build` cythonizes and compiles the extension in
place with zig, and the import loads the freshly built `demo._core` extension module.

## Command reference

| Command | What it does | Key flags |
|---------|--------------|-----------|
| `zang new <name>` | Create a new project in `./<name>/`. | `--with-c/--no-c`, `--python 3.10`, `--no-git` |
| `zang init` | Initialise a project in the current directory. | `--name`, `--with-c/--no-c`, `--python`, `--no-git` |
| `zang build` | Cythonize and compile the extension(s) in place using zig. | `--release` (`-O3`), `--target <zig-triple>` |
| `zang add <pkgs...>` | Add Python dependency(ies) (`uv add`). | `--dev` |
| `zang remove <pkgs...>` | Remove Python dependency(ies) (`uv remove`). | `--dev` |
| `zang add-c <refs...>` | Add Conan C/C++ requirement(s) and re-resolve flags. | — |
| `zang remove-c <refs...>` | Remove Conan C/C++ requirement(s) and re-resolve flags. | — |
| `zang run -- <cmd...>` | Run a command inside the project venv (`uv run`). | — |
| `zang test [args...]` | Run the test suite (`uv run pytest`); extra args forwarded to pytest. | — |
| `zang clean` | Remove build artefacts (`build/`, generated `*.c`, `*.so`/`*.pyd`, `.zang/`). | — |
| `zang info` | Print the resolved `[tool.zang]` configuration and environment. | — |

## How it works

```
.pyx ──cythonize (setup.py)──▶ .c ──zig cc (CC/LDSHARED env)──▶ .so/.pyd ──▶ import <package>._core
                                          ▲
                          ZANG_* (Conan flags) when --with-c
```

1. **`.pyx → .c`** — the generated `setup.py` runs `cythonize` on each module listed in
   `[tool.zang].modules`.
2. **`.c → .so`/`.pyd`** — the build runs under `uv run`, with the four distutils compiler hooks
   pointed at the `ziglang` wheel:

   | Var | Value |
   |-----|-------|
   | `CC` | `python -m ziglang cc` |
   | `CXX` | `python -m ziglang c++` |
   | `LDSHARED` | `python -m ziglang cc -shared` |
   | `AR` | `python -m ziglang ar` |

   `CFLAGS` is `-O2` by default, `-O3` with `--release`.
3. **import** — the compiled extension lands next to its source as `<package>._core` and is
   importable directly.

A directory is a zang project when its `pyproject.toml` carries a `[tool.zang]` table. `zang`
commands walk up from the current directory to find it.

### Generated project layout

```
<root>/
  pyproject.toml        build-system + [project] + [tool.zang] + [dependency-groups]
  setup.py              reads [tool.zang], cythonizes, applies ZANG_* flags
  conanfile.txt         (only with --with-c) Conan [requires]
  .gitignore
  README.md
  src/<package>/
    __init__.py         re-exports from ._core
    _core.pyx           Cython source -> <package>._core
  .zang/                tool work dir (gitignored): Conan output, flags.json
```

The generated `pyproject.toml` declares the full build/ship contract, including
`build-system.requires = ["setuptools>=74.1", "cython>=3.1", "ziglang>=0.13"]` with the
`setuptools.build_meta` backend.

## Cross-compilation

Pass a zig target triple to retarget the build — no extra toolchain needed:

```
zang build --target aarch64-linux-gnu
```

The triple is appended as `-target <triple>` to the zig `CC`, `CXX`, and `LDSHARED` invocations.

## C/C++ dependencies (Conan)

Enable Conan when creating the project, then add native requirements and build:

```
zang new app --with-c
cd app
zang add-c zlib/1.3.1
zang build
```

`zang add-c` records the requirement in `conanfile.txt` and re-resolves it with Conan. On
`zang build`, Conan provides the resolved include directories, library directories, and library
names, which are exported to the build (`ZANG_INCLUDE_DIRS`, `ZANG_LIBRARY_DIRS`, `ZANG_LIBRARIES`)
and applied to each `Extension`. Conan itself is bootstrapped automatically the first time it is
needed.

## License

MIT
