# zang — Acceptance criteria

Maps the original user goals to concrete, verifiable checks. This is the definition of done for
the Tester. Each box must be demonstrable by running the listed commands and observing the result.

---

## Goal 1 — Standalone Python CLI

- [ ] `zang` installs as a standalone tool (`uv tool install zang`) and `zang --help` lists all
      11 commands: `new`, `init`, `build`, `add`, `remove`, `add-c`, `remove-c`, `run`, `test`,
      `clean`, `info`.
- [ ] The tool is pure Python and ships no compiled code (`zang` works on a machine with no system
      C compiler installed).
- [ ] Invoking `zang` with no arguments prints help (non-error) rather than crashing.

**How to verify**
```
uv tool install zang
zang --help
zang
```

---

## Goal 2 — Manages Cython projects (create / init)

- [ ] `zang new demo` creates `./demo/` with the documented layout: `pyproject.toml`, `setup.py`,
      `.gitignore`, `README.md`, and `src/demo/{__init__.py,_core.pyx}`.
- [ ] `zang init` in an empty directory produces the same project marked by a `[tool.zang]` table,
      defaulting the package name to the directory name (or `--name`).
- [ ] `zang info` from inside a project prints the resolved `[tool.zang]` config (package, modules,
      with_c); `zang clean` removes build artefacts (`build/`, generated `*.c`, `*.so`/`*.pyd`,
      `.zang/`).

**How to verify**
```
zang new demo
ls demo demo/src/demo
cd demo && zang info && cd ..
mkdir blank && cd blank && zang init --name blank && ls -a
```

---

## Goal 3 — `pyproject.toml` carries all compile/build/ship deps

- [ ] The generated `pyproject.toml` contains a `build-system` with
      `requires = ["setuptools>=74.1", "cython>=3.1", "ziglang>=0.13"]` and backend
      `setuptools.build_meta`.
- [ ] It contains a `[tool.zang]` table (`package`, `modules`, `with_c`) that marks the directory
      as a zang project, plus `[project]` and `[dependency-groups]`.
- [ ] A clean checkout builds from `pyproject.toml` alone with no globally installed compiler or
      Cython (everything resolves through uv).

**How to verify**
```
cd demo
grep -A3 'build-system' pyproject.toml
grep -A4 'tool.zang' pyproject.toml
```

---

## Goal 4 — Compilation uses the `ziglang` module as the C compiler

- [ ] `zang new demo && cd demo && zang build` produces `src/demo/_core*.so` (or `*.pyd`) and
      `uv run python -c "import demo._core; print(demo._core.hello())"` succeeds.
- [ ] The build sets distutils' compiler hooks to the zig wheel
      (`CC=python -m ziglang cc`, `LDSHARED=python -m ziglang cc -shared`, plus `CXX`/`AR`);
      no system `cc`/`gcc`/`clang` is invoked.
- [ ] `zang build --release` builds with `-O3`; `zang build --target aarch64-linux-gnu`
      cross-compiles and emits an aarch64 extension (`file src/demo/_core*.so` reports the target
      arch).

**How to verify**
```
zang new demo && cd demo
zang build
uv run python -c "import demo._core; print(demo._core.hello())"
ls src/demo/_core*.so
zang build --release
zang build --target aarch64-linux-gnu && file src/demo/_core*.so
```

---

## Goal 5 — Generated projects are managed by uv

- [ ] `zang add rich` / `zang remove rich` update the project dependencies via `uv add`/`uv remove`
      (and `--dev` targets the dev group).
- [ ] `zang run -- python -c "print(1)"` executes inside the project's uv venv; `zang test`
      runs `uv run pytest` and forwards extra args.
- [ ] After `zang add`, the project's `uv.lock` and `pyproject.toml` reflect the new dependency.

**How to verify**
```
cd demo
zang add rich && grep rich pyproject.toml
zang run -- python -c "import rich; print('ok')"
zang test -k nothing || true
zang remove rich
```

---

## Goal 6 — Built-in C/C++ package manager (Conan)

- [ ] `zang new app --with-c` generates a project with `with_c = true` and a `conanfile.txt`.
- [ ] `zang add-c zlib/1.3.1` records the requirement in `conanfile.txt` and re-resolves it;
      `zang remove-c zlib/1.3.1` removes it. Conan is auto-bootstrapped on first use
      (`uv add --dev conan` + `conan profile detect`).
- [ ] `zang build` in a `--with-c` project resolves Conan `cpp_info` into
      `ZANG_INCLUDE_DIRS`/`ZANG_LIBRARY_DIRS`/`ZANG_LIBRARIES`, which are applied to the
      `Extension` so a module using the C library compiles and imports successfully.

**How to verify**
```
zang new app --with-c && cd app
grep with_c pyproject.toml
zang add-c zlib/1.3.1 && cat conanfile.txt
zang build
uv run python -c "import app._core; print('ok')"
```
