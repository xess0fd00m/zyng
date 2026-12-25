"""CLI tests using Typer's CliRunner.

These are hermetic: every shell-out funnels through ``uvtool._run``, which we
monkeypatch to record argv/cwd/env instead of spawning real processes.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import List

import pytest
from typer.testing import CliRunner

from zyng import conan, gitdep, scaffold, stubgen, uvtool
from zyng.cli import _name_from_conan_ref, _name_from_git_url, _name_from_include_dir, app
from zyng.conan import ConanPackage
from zyng.gitdep import GitDependency
from zyng.project import Project

runner = CliRunner()

ALL_COMMANDS = [
    "new",
    "build",
    "add",
    "remove",
    "add-c",
    "remove-c",
    "gen-stubs",
    "run",
    "test",
    "clean",
    "info",
]


@pytest.fixture(autouse=True)
def _no_real_autopxd(monkeypatch):
    """Prevent add-c's automatic post-install stub generation from shelling out for real.

    Every add-c test that doesn't care about stub generation specifically
    would otherwise spawn a real autopxd2 subprocess (a hard zyng dependency,
    but still an external process not worth paying for in every unrelated
    add-c test). Tests that exercise stubgen.generate's real behavior override
    this with their own monkeypatch.
    """
    monkeypatch.setattr(
        stubgen, "generate", lambda include_dir, name, header=None: include_dir / f"{name}.pxd"
    )


@pytest.fixture
def recorder(monkeypatch, tmp_path):
    """Patch uvtool._run to capture calls without spawning processes.

    ``uv tool dir`` (used to resolve the shared, non-vendored ``ziglang``
    install) is faked to return a path under ``tmp_path`` so tests exercising
    the default (shared) mode don't depend on a real uv install.
    """
    calls: List[dict] = []
    fake_tool_dir = tmp_path / "_uv_tool_dir"

    def fake_run(argv, cwd=None, env=None, check=True, capture=False):
        calls.append(
            {
                "argv": [str(a) for a in argv],
                "cwd": str(cwd) if cwd is not None else None,
                "env": dict(env) if env is not None else None,
            }
        )
        if list(argv[:3]) == ["uv", "tool", "dir"]:
            return subprocess.CompletedProcess(argv, 0, stdout=str(fake_tool_dir), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(uvtool, "_run", fake_run)
    return calls


def _make_project(tmp_path: Path, vendor_zig: bool = True) -> Path:
    # Vendored by default in tests -- gives a predictable "python -m ziglang
    # ..." CC/CXX/AR without depending on the (faked) shared uv-tool install;
    # the shared default is covered by its own tests below.
    scaffold.render_project(tmp_path, name="demo", python="3.10", vendor_zig=vendor_zig)
    return tmp_path


# --- help / command surface -------------------------------------------------


def test_root_help_lists_all_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ALL_COMMANDS:
        assert cmd in result.output, f"{cmd} missing from --help"


def test_no_args_prints_help_non_error() -> None:
    result = runner.invoke(app, [])
    assert result.exit_code == 0
    assert "Usage" in result.output


@pytest.mark.parametrize("cmd", ALL_COMMANDS)
def test_each_subcommand_help_works(cmd: str) -> None:
    result = runner.invoke(app, [cmd, "--help"])
    assert result.exit_code == 0, f"{cmd} --help failed: {result.output}"
    assert "Usage" in result.output


# --- commands run outside a project error cleanly ---------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["build"],
        ["add", "rich"],
        ["remove", "rich"],
        ["add-c", "zlib", "--include", "."],
        ["remove-c", "zlib"],
        ["gen-stubs", "zlib"],
        ["run", "python", "-c", "print(1)"],
        ["test"],
        ["clean"],
        ["info"],
    ],
)
def test_commands_outside_project_error(tmp_path: Path, monkeypatch, args) -> None:
    monkeypatch.chdir(tmp_path)  # empty dir, no pyproject
    result = runner.invoke(app, args)
    assert result.exit_code != 0, f"{args} should fail outside a project"
    combined = result.output + (result.stderr if _has_stderr(result) else "")
    assert "Not inside a zyng project" in combined or "Error" in combined


def _has_stderr(result) -> bool:
    try:
        return bool(result.stderr)
    except (ValueError, AttributeError):
        return False


# --- wrapper argv assembly (no real processes) ------------------------------


def test_add_builds_uv_add_argv(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "rich"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "add", "rich"]
    assert recorder[-1]["cwd"] == str(tmp_path.resolve())


def test_add_dev_appends_flag(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "--dev", "pytest", "ruff"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "add", "--dev", "pytest", "ruff"]


def test_add_passes_git_url_straight_through(tmp_path, monkeypatch, recorder) -> None:
    # There is no add-git command in the basic rebuild -- a git-URL-looking
    # string is just uv's problem now.
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "https://github.com/madler/zlib"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "add", "https://github.com/madler/zlib"]


def test_remove_builds_uv_remove_argv(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["remove", "rich"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "remove", "rich"]


def test_run_builds_uv_run_argv(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["run", "python", "-c", "print(1)"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "run", "python", "-c", "print(1)"]


def test_test_forwards_positional_args(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["test", "tests/foo.py"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "run", "pytest", "tests/foo.py"]


def test_test_forwards_option_args(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["test", "-k", "nothing"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "run", "pytest", "-k", "nothing"]


def test_test_forwards_mixed_args(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["test", "tests/foo.py", "-k", "somefilter", "-q"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == [
        "uv",
        "run",
        "pytest",
        "tests/foo.py",
        "-k",
        "somefilter",
        "-q",
    ]


def test_build_builds_setup_argv_with_zig_env(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["build"])
    assert result.exit_code == 0, result.output
    last = recorder[-1]
    assert last["argv"] == ["uv", "run", "--no-sync", "python", "setup.py", "build_ext", "--inplace"]
    env = last["env"]
    assert env is not None
    assert env["CC"] == "python -m ziglang cc"
    assert env["LDSHARED"] == "python -m ziglang cc -shared"
    assert env["CFLAGS"] == "-O2"


def test_build_release_sets_o3(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["build", "--release"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["env"]["CFLAGS"] == "-O3"


def test_build_target_appends_target(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["build", "--target", "aarch64-linux-gnu"])
    assert result.exit_code == 0, result.output
    env = recorder[-1]["env"]
    assert env["CC"].endswith("-target aarch64-linux-gnu")
    assert env["LDSHARED"].endswith("-target aarch64-linux-gnu")


def test_clean_removes_artifacts(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "build").mkdir()
    (tmp_path / "src/demo/_core.c").write_text("/* generated */\n")
    so = tmp_path / "src/demo/_core.cpython-314-x86_64-linux-gnu.so"
    so.write_bytes(b"\x7fELF")
    result = runner.invoke(app, ["clean"])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / "src/demo/_core.c").exists()
    assert not so.exists()


def test_clean_never_touches_include_or_lib(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "include" / "zlib").mkdir(parents=True)
    (tmp_path / "include" / "zlib" / "zlib.h").write_text("/* header */\n")
    (tmp_path / "lib" / "zlib").mkdir(parents=True)
    (tmp_path / "lib" / "zlib" / "libz.a").write_bytes(b"\x00")
    result = runner.invoke(app, ["clean"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "include" / "zlib" / "zlib.h").exists()
    assert (tmp_path / "lib" / "zlib" / "libz.a").exists()


def test_new_passes_zig_env_to_uv_sync(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git"])
    assert result.exit_code == 0, result.output
    sync_calls = [c for c in recorder if c["argv"][:2] == ["uv", "sync"]]
    assert sync_calls, "expected a `uv sync` call"
    assert "--no-install-project" in sync_calls[-1]["argv"]
    env = sync_calls[-1]["env"]
    assert env is not None and env["CC"].endswith(" -m ziglang cc"), env


def test_new_builds_extension_separately_for_visible_progress(
    tmp_path, monkeypatch, recorder
) -> None:
    # uv sync installs the project's own build in a hidden, captured step
    # (only surfaced on failure) -- zyng new instead syncs deps with
    # --no-install-project (visible download progress) and then builds the
    # extension itself via a plain `uv run` subprocess, which streams zig's
    # actual compile commands live.
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git"])
    assert result.exit_code == 0, result.output
    build_calls = [
        c
        for c in recorder
        if c["argv"] == ["uv", "run", "--no-sync", "python", "setup.py", "build_ext", "--inplace"]
    ]
    assert build_calls, "expected zyng to build the extension itself, not via uv sync"
    env = build_calls[-1]["env"]
    assert env is not None and env["CC"].endswith(" -m ziglang cc"), env


def test_new_default_uses_shared_zig_not_vendored(tmp_path, monkeypatch, recorder) -> None:
    """By default, `zyng new` shares one zig install instead of vendoring it."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git"])
    assert result.exit_code == 0, result.output

    pyproject = (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")
    assert "vendor-zig = false" in pyproject
    assert '"ziglang' not in pyproject.split("[dependency-groups]")[1]

    # first use on this machine ensures the shared env exists
    assert any(c["argv"][:3] == ["uv", "tool", "install"] for c in recorder)
    build_calls = [
        c
        for c in recorder
        if c["argv"] == ["uv", "run", "--no-sync", "python", "setup.py", "build_ext", "--inplace"]
    ]
    assert build_calls
    cc = build_calls[-1]["env"]["CC"]
    assert cc != "python -m ziglang cc"  # resolved to the shared env's own interpreter
    assert cc.endswith(" -m ziglang cc")


def test_new_vendor_zig_flag_pins_project_dependency(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git", "--vendor-zig"])
    assert result.exit_code == 0, result.output

    pyproject = (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")
    assert "vendor-zig = true" in pyproject
    assert '"ziglang>=0.13"' in pyproject.split("[dependency-groups]")[1]

    # vendored mode never needs the shared uv-tool install
    assert not any(c["argv"][:3] == ["uv", "tool", "install"] for c in recorder)
    build_calls = [
        c
        for c in recorder
        if c["argv"] == ["uv", "run", "--no-sync", "python", "setup.py", "build_ext", "--inplace"]
    ]
    assert build_calls
    assert build_calls[-1]["env"]["CC"] == "python -m ziglang cc"


def test_new_no_sync_skips_venv_and_sync(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git", "--no-sync"])
    assert result.exit_code == 0, result.output
    assert recorder == [], "no `uv venv`/`uv sync` calls expected with --no-sync"
    # files are still rendered
    assert (tmp_path / "demo" / "pyproject.toml").is_file()
    assert (tmp_path / "demo" / "src" / "demo" / "_core.pyx").is_file()


def test_new_without_no_sync_still_syncs_and_builds(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git"])
    assert result.exit_code == 0, result.output
    assert any(c["argv"][:2] == ["uv", "venv"] for c in recorder)
    assert any(c["argv"][:2] == ["uv", "sync"] for c in recorder)
    assert any(c["argv"][:2] == ["uv", "run"] for c in recorder)


def test_new_reports_progress_for_deps_and_build(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git"])
    assert result.exit_code == 0, result.output
    output = result.output.lower()
    assert "installed build dependencies" in output
    assert "compiled the extension" in output


def test_new_no_sync_skips_build_messages(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git", "--no-sync"])
    assert result.exit_code == 0, result.output
    output = result.output.lower()
    assert "installed build dependencies" not in output
    assert "compiled the extension" not in output


def test_info_runs_in_project(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0, result.output
    assert "demo" in result.output
    assert "package" in result.output


# ---------------------------------------------------------------------------
# add-c name inference helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/quentindemetz/libdbf", "libdbf"),
        ("https://github.com/quentindemetz/libdbf.git", "libdbf"),
        ("https://github.com/quentindemetz/libdbf/", "libdbf"),
        ("git@github.com:quentindemetz/libdbf.git", "libdbf"),
    ],
)
def test_name_from_git_url(url: str, expected: str) -> None:
    assert _name_from_git_url(url) == expected


@pytest.mark.parametrize(
    "ref, expected",
    [
        ("fmt/10.2.1", "fmt"),
        ("zlib/1.3.1@user/channel", "zlib"),
    ],
)
def test_name_from_conan_ref(ref: str, expected: str) -> None:
    assert _name_from_conan_ref(ref) == expected


def test_name_from_include_dir_uses_parent_for_generic_dirname(tmp_path: Path) -> None:
    assert _name_from_include_dir(tmp_path / "zlib" / "include") == "zlib"


def test_name_from_include_dir_uses_own_name_when_not_generic(tmp_path: Path) -> None:
    assert _name_from_include_dir(tmp_path / "zlib") == "zlib"


# ---------------------------------------------------------------------------
# add-c / remove-c (local include/lib dirs, no package manager)
# ---------------------------------------------------------------------------


def _fake_c_dep(tmp_path: Path, name: str = "zlib", with_lib: bool = True):
    src_include = tmp_path.parent / f"{name}-include"
    src_include.mkdir(exist_ok=True)
    (src_include / f"{name}.h").write_text("/* header */\n")
    src_lib = None
    if with_lib:
        src_lib = tmp_path.parent / f"{name}-lib"
        src_lib.mkdir(exist_ok=True)
        (src_lib / f"lib{name}.a").write_bytes(b"\x00")
    return src_include, src_lib


def test_add_c_copies_include_and_registers_dependency(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, src_lib = _fake_c_dep(tmp_path)

    result = runner.invoke(
        app,
        ["add-c", "zlib", "--include", str(src_include), "--lib", str(src_lib), "--library", "z"],
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "include/zlib/zlib.h").is_file()
    assert (tmp_path / "lib/zlib/libzlib.a").is_file()

    project = Project.load(tmp_path)
    dep = project.find_c_dependency("zlib")
    assert dep is not None
    assert dep.include == "include/zlib"
    assert dep.lib == "lib/zlib"
    assert dep.libraries == ["z"]


def test_add_c_header_only_omits_lib(tmp_path, monkeypatch) -> None:
    # A header-only dependency (no --lib) has no library file to link, so no
    # -l<name> flag should be defaulted -- only a --lib dep gets that default.
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="headeronly", with_lib=False)

    result = runner.invoke(app, ["add-c", "headeronly", "--include", str(src_include)])
    assert result.exit_code == 0, result.output

    project = Project.load(tmp_path)
    dep = project.find_c_dependency("headeronly")
    assert dep is not None
    assert dep.lib is None
    assert dep.libraries == []
    assert "note" not in result.output.lower()


def test_add_c_with_lib_defaults_library_name(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, src_lib = _fake_c_dep(tmp_path, name="zlib", with_lib=True)

    result = runner.invoke(
        app, ["add-c", "zlib", "--include", str(src_include), "--lib", str(src_lib)]
    )
    assert result.exit_code == 0, result.output

    project = Project.load(tmp_path)
    dep = project.find_c_dependency("zlib")
    assert dep is not None
    assert dep.libraries == ["zlib"]  # defaulted, with a printed caveat
    assert "note" in result.output.lower()


def test_add_c_invalid_name_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="bad", with_lib=False)
    result = runner.invoke(app, ["add-c", "../escape", "--include", str(src_include)])
    assert result.exit_code != 0


def test_add_c_duplicate_without_force_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    result = runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    assert result.exit_code != 0


def test_add_c_force_overwrites(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    result = runner.invoke(app, ["add-c", "zlib", "--include", str(src_include), "--force"])
    assert result.exit_code == 0, result.output
    project = Project.load(tmp_path)
    assert len([d for d in project.c_dependencies if d.name == "zlib"]) == 1


def test_add_c_reverts_copied_files_on_pyproject_failure(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    from zyng import project as project_mod

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(project_mod, "update_c_dependencies", boom)
    # cli imported the name directly, so patch it there too
    monkeypatch.setattr("zyng.cli.update_c_dependencies", boom)

    result = runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    assert result.exit_code != 0
    assert not (tmp_path / "include/zlib").exists()


# --- gen-stubs / add-c's automatic stub generation --------------------------


def test_add_c_triggers_stub_generation(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    calls = []

    def fake_generate(include_dir, name, header=None):
        calls.append((include_dir, name, header))
        return include_dir / f"{name}.pxd"

    monkeypatch.setattr(stubgen, "generate", fake_generate)

    result = runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    assert result.exit_code == 0, result.output
    assert calls == [(tmp_path / "include/zlib", "zlib", None)]
    assert "generated" in result.output.lower()


def test_add_c_stub_generation_failure_is_a_warning_not_fatal(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    def boom(include_dir, name, header=None):
        raise RuntimeError("'autopxd -I ... zlib.h zlib.pxd' failed (exit 1); see autopxd2's output above.")

    monkeypatch.setattr(stubgen, "generate", boom)

    result = runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    assert result.exit_code == 0, result.output  # add-c itself still succeeds
    combined = result.output + (result.stderr if _has_stderr(result) else "")
    assert "warning" in combined.lower()
    assert Project.load(tmp_path).find_c_dependency("zlib") is not None


def test_gen_stubs_generates_and_reports(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])

    calls = []

    def fake_generate(include_dir, name, header=None):
        calls.append((include_dir, name, header))
        output = include_dir / f"{name}.pxd"
        output.write_text("cdef extern from \"zlib.h\":\n    pass\n")
        return output

    monkeypatch.setattr(stubgen, "generate", fake_generate)

    result = runner.invoke(app, ["gen-stubs", "zlib"])
    assert result.exit_code == 0, result.output
    assert calls == [(tmp_path / "include/zlib", "zlib", None)]
    assert (tmp_path / "include/zlib/zlib.pxd").is_file()


def test_gen_stubs_passes_explicit_header(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])

    calls = []
    monkeypatch.setattr(
        stubgen,
        "generate",
        lambda include_dir, name, header=None: calls.append((include_dir, name, header))
        or include_dir / f"{name}.pxd",
    )

    result = runner.invoke(app, ["gen-stubs", "zlib", "--header", "zlib.h"])
    assert result.exit_code == 0, result.output
    assert calls == [(tmp_path / "include/zlib", "zlib", tmp_path / "include/zlib/zlib.h")]


def test_gen_stubs_unknown_dependency_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["gen-stubs", "nonexistent"])
    assert result.exit_code != 0


def test_gen_stubs_reports_failure(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])

    def boom(include_dir, name, header=None):
        raise RuntimeError("ambiguous headers")

    monkeypatch.setattr(stubgen, "generate", boom)

    result = runner.invoke(app, ["gen-stubs", "zlib"])
    assert result.exit_code != 0

# --- add-c --conan (Conan backend) ------------------------------------------


def _fake_conan_install(tmp_path: Path, name: str = "fmt", with_lib: bool = True):
    """Build a fake ConanPackage plus the on-disk files it points at."""
    deploy_include = tmp_path.parent / f"{name}-conan-include"
    deploy_include.mkdir(exist_ok=True)
    (deploy_include / f"{name}.h").write_text("/* header */\n")
    deploy_lib = None
    libraries = [name]
    if with_lib:
        deploy_lib = tmp_path.parent / f"{name}-conan-lib"
        deploy_lib.mkdir(exist_ok=True)
        (deploy_lib / f"lib{name}.a").write_bytes(b"\x00")
    else:
        libraries = []
    return ConanPackage(include=deploy_include, lib=deploy_lib, libraries=libraries)


def test_add_c_conan_installs_and_registers_dependency(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    package = _fake_conan_install(tmp_path, name="fmt")

    calls = []

    def fake_install(project, ref, options, deploy_dir):
        calls.append((ref, list(options), deploy_dir))
        return package

    monkeypatch.setattr(conan, "install", fake_install)

    result = runner.invoke(
        app, ["add-c", "fmt", "--conan", "fmt/10.2.1", "--conan-option", "shared=False"]
    )
    assert result.exit_code == 0, result.output
    assert (tmp_path / "include/fmt/fmt.h").is_file()
    assert (tmp_path / "lib/fmt/libfmt.a").is_file()
    assert calls == [("fmt/10.2.1", ["shared=False"], calls[0][2])]

    project = Project.load(tmp_path)
    dep = project.find_c_dependency("fmt")
    assert dep is not None
    assert dep.include == "include/fmt"
    assert dep.lib == "lib/fmt"
    assert dep.libraries == ["fmt"]
    assert dep.source is not None
    assert dep.source.kind == "conan"
    assert dep.source.ref == "fmt/10.2.1"
    assert dep.source.options == ["shared=False"]


def test_add_c_conan_header_only_package(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    package = _fake_conan_install(tmp_path, name="headeronly", with_lib=False)
    monkeypatch.setattr(conan, "install", lambda project, ref, options, deploy_dir: package)

    result = runner.invoke(app, ["add-c", "headeronly", "--conan", "headeronly/1.0"])
    assert result.exit_code == 0, result.output

    project = Project.load(tmp_path)
    dep = project.find_c_dependency("headeronly")
    assert dep is not None
    assert dep.lib is None
    assert dep.libraries == []
    assert not (tmp_path / "lib/headeronly").exists()


def test_add_c_conan_library_override(tmp_path, monkeypatch) -> None:
    # --library should win over whatever Conan's cpp_info reports.
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    package = _fake_conan_install(tmp_path, name="zlib")
    monkeypatch.setattr(conan, "install", lambda project, ref, options, deploy_dir: package)

    result = runner.invoke(
        app, ["add-c", "zlib", "--conan", "zlib/1.3.1", "--library", "z_custom"]
    )
    assert result.exit_code == 0, result.output
    dep = Project.load(tmp_path).find_c_dependency("zlib")
    assert dep is not None
    assert dep.libraries == ["z_custom"]


def test_add_c_conan_and_include_mutually_exclusive(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    result = runner.invoke(
        app, ["add-c", "zlib", "--include", str(src_include), "--conan", "zlib/1.3.1"]
    )
    assert result.exit_code != 0


def test_add_c_conan_option_without_conan_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    result = runner.invoke(
        app,
        ["add-c", "zlib", "--include", str(src_include), "--conan-option", "shared=False"],
    )
    assert result.exit_code != 0


def test_add_c_requires_include_conan_or_git(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add-c"])
    assert result.exit_code != 0


def test_add_c_bare_name_is_conan_shorthand(tmp_path, monkeypatch) -> None:
    # No --include/--conan/--git: a bare positional NAME is shorthand for
    # `--conan NAME`, since Conan is zyng's default C/C++ dependency source.
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    package = _fake_conan_install(tmp_path, name="fmt")

    calls = []

    def fake_install(project, ref, options, deploy_dir):
        calls.append((ref, list(options)))
        return package

    monkeypatch.setattr(conan, "install", fake_install)

    result = runner.invoke(app, ["add-c", "fmt/10.2.1"])
    assert result.exit_code == 0, result.output
    assert calls == [("fmt/10.2.1", [])]

    dep = Project.load(tmp_path).find_c_dependency("fmt")
    assert dep is not None
    assert dep.source is not None
    assert dep.source.kind == "conan"
    assert dep.source.ref == "fmt/10.2.1"


def test_add_c_bare_name_conan_shorthand_with_name_override(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    package = _fake_conan_install(tmp_path, name="fmt")
    monkeypatch.setattr(conan, "install", lambda project, ref, options, deploy_dir: package)

    result = runner.invoke(app, ["add-c", "fmt/10.2.1", "--name", "myfmt"])
    assert result.exit_code == 0, result.output
    assert Project.load(tmp_path).find_c_dependency("myfmt") is not None
    assert Project.load(tmp_path).find_c_dependency("fmt") is None


def test_add_c_conan_install_failure_reports_error(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)

    def boom(ref, options, deploy_dir):
        raise RuntimeError("conan install failed")

    monkeypatch.setattr(conan, "install", boom)

    result = runner.invoke(app, ["add-c", "zlib", "--conan", "zlib/1.3.1"])
    assert result.exit_code != 0
    assert not (tmp_path / "include/zlib").exists()
    assert Project.load(tmp_path).find_c_dependency("zlib") is None


# --- add-c --git (git backend) ----------------------------------------------


def _fake_git_result(
    tmp_path: Path, name: str = "mylib", with_lib: bool = True, build_recipe: str = "cmake"
):
    """Build a fake GitDependency plus the on-disk files it points at."""
    resolved_include = tmp_path.parent / f"{name}-git-include"
    resolved_include.mkdir(exist_ok=True)
    (resolved_include / f"{name}.h").write_text("/* header */\n")
    resolved_lib = None
    if with_lib:
        resolved_lib = tmp_path.parent / f"{name}-git-lib"
        resolved_lib.mkdir(exist_ok=True)
        (resolved_lib / f"lib{name}.a").write_bytes(b"\x00")
    return GitDependency(include=resolved_include, lib=resolved_lib, build_recipe=build_recipe)


def test_add_c_git_builds_and_registers_dependency(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = _fake_git_result(tmp_path, name="mylib")

    calls = []

    def fake_fetch_and_build(project, url, rev, build, clone_dir, install_dir, target=None):
        calls.append((url, rev, build))
        return result

    monkeypatch.setattr(gitdep, "fetch_and_build", fake_fetch_and_build)

    cmd_result = runner.invoke(
        app,
        ["add-c", "--git", "https://example.com/mylib", "--rev", "v1.0", "--library", "mylib"],
    )
    assert cmd_result.exit_code == 0, cmd_result.output
    assert (tmp_path / "include/mylib/mylib.h").is_file()
    assert (tmp_path / "lib/mylib/libmylib.a").is_file()
    # --build omitted -- None flows through to fetch_and_build, which auto-detects.
    assert calls == [("https://example.com/mylib", "v1.0", None)]

    project = Project.load(tmp_path)
    dep = project.find_c_dependency("mylib")
    assert dep is not None
    assert dep.include == "include/mylib"
    assert dep.lib == "lib/mylib"
    assert dep.source is not None
    assert dep.source.kind == "git"
    assert dep.source.url == "https://example.com/mylib"
    assert dep.source.rev == "v1.0"
    assert dep.source.build == "cmake"


def test_add_c_git_infers_name_from_url(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = _fake_git_result(tmp_path, name="libdbf")
    monkeypatch.setattr(gitdep, "fetch_and_build", lambda *a, **k: result)

    cmd_result = runner.invoke(
        app, ["add-c", "--git", "https://github.com/quentindemetz/libdbf"]
    )
    assert cmd_result.exit_code == 0, cmd_result.output
    dep = Project.load(tmp_path).find_c_dependency("libdbf")
    assert dep is not None


def test_add_c_git_name_option_overrides_inferred_name(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = _fake_git_result(tmp_path, name="mylib2")
    monkeypatch.setattr(gitdep, "fetch_and_build", lambda *a, **k: result)

    cmd_result = runner.invoke(
        app, ["add-c", "--git", "https://example.com/mylib", "--name", "mylib2"]
    )
    assert cmd_result.exit_code == 0, cmd_result.output
    assert Project.load(tmp_path).find_c_dependency("mylib2") is not None
    assert Project.load(tmp_path).find_c_dependency("mylib") is None


def test_add_c_name_positional_and_option_conflict_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app, ["add-c", "mylib", "--git", "https://example.com/mylib", "--name", "other"]
    )
    assert result.exit_code != 0


def test_add_c_conan_infers_name_from_ref(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    package = _fake_conan_install(tmp_path, name="fmt")
    monkeypatch.setattr(conan, "install", lambda project, ref, options, deploy_dir: package)

    result = runner.invoke(app, ["add-c", "--conan", "fmt/10.2.1"])
    assert result.exit_code == 0, result.output
    assert Project.load(tmp_path).find_c_dependency("fmt") is not None


def test_add_c_include_infers_name_from_generic_dirname(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    lib_root = tmp_path.parent / "zlib"
    src_include = lib_root / "include"
    src_include.mkdir(parents=True)
    (src_include / "zlib.h").write_text("/* header */\n")

    result = runner.invoke(app, ["add-c", "--include", str(src_include)])
    assert result.exit_code == 0, result.output
    assert Project.load(tmp_path).find_c_dependency("zlib") is not None


def test_add_c_git_plain_build_recipe(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = _fake_git_result(tmp_path, name="headeronly", with_lib=False, build_recipe="plain")

    def fake_fetch_and_build(project, url, rev, build, clone_dir, install_dir, target=None):
        assert build == "plain"
        return result

    monkeypatch.setattr(gitdep, "fetch_and_build", fake_fetch_and_build)

    cmd_result = runner.invoke(
        app, ["add-c", "headeronly", "--git", "https://example.com/headeronly", "--build", "plain"]
    )
    assert cmd_result.exit_code == 0, cmd_result.output
    dep = Project.load(tmp_path).find_c_dependency("headeronly")
    assert dep is not None
    assert dep.lib is None
    assert dep.source.build == "plain"


def test_add_c_git_target_passed_through_and_note_printed(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = _fake_git_result(tmp_path, name="mylib")

    calls = []

    def fake_fetch_and_build(project, url, rev, build, clone_dir, install_dir, target=None):
        calls.append(target)
        return result

    monkeypatch.setattr(gitdep, "fetch_and_build", fake_fetch_and_build)

    cmd_result = runner.invoke(
        app,
        ["add-c", "--git", "https://example.com/mylib", "--target", "x86_64-windows-gnu"],
    )
    assert cmd_result.exit_code == 0, cmd_result.output
    assert calls == ["x86_64-windows-gnu"]
    normalized_output = " ".join(cmd_result.output.split())
    assert "zyng build --target x86_64-windows-gnu" in normalized_output


def test_add_c_target_without_git_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    result = runner.invoke(
        app,
        ["add-c", "zlib", "--include", str(src_include), "--target", "x86_64-windows-gnu"],
    )
    assert result.exit_code != 0


def test_add_c_git_and_include_mutually_exclusive(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    result = runner.invoke(
        app, ["add-c", "zlib", "--include", str(src_include), "--git", "https://example.com/zlib"]
    )
    assert result.exit_code != 0


def test_add_c_rev_without_git_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    result = runner.invoke(
        app, ["add-c", "zlib", "--include", str(src_include), "--rev", "v1.0"]
    )
    assert result.exit_code != 0


def test_add_c_git_unknown_build_recipe_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app, ["add-c", "mylib", "--git", "https://example.com/mylib", "--build", "configure"]
    )
    assert result.exit_code != 0


def test_add_c_git_no_include_found_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        gitdep,
        "fetch_and_build",
        lambda *a, **k: GitDependency(include=None, lib=None, build_recipe="cmake"),
    )

    result = runner.invoke(app, ["add-c", "mylib", "--git", "https://example.com/mylib"])
    assert result.exit_code != 0
    assert Project.load(tmp_path).find_c_dependency("mylib") is None


def test_add_c_git_build_failure_reports_error(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)

    def boom(project, url, rev, build, clone_dir, install_dir, target=None):
        raise RuntimeError("git clone failed")

    monkeypatch.setattr(gitdep, "fetch_and_build", boom)

    result = runner.invoke(app, ["add-c", "mylib", "--git", "https://example.com/mylib"])
    assert result.exit_code != 0
    assert not (tmp_path / "include/mylib").exists()
    assert Project.load(tmp_path).find_c_dependency("mylib") is None



def test_remove_c_removes_dependency_and_files(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, src_lib = _fake_c_dep(tmp_path)
    runner.invoke(
        app,
        ["add-c", "zlib", "--include", str(src_include), "--lib", str(src_lib)],
    )

    result = runner.invoke(app, ["remove-c", "zlib"])
    assert result.exit_code == 0, result.output
    assert Project.load(tmp_path).find_c_dependency("zlib") is None
    assert not (tmp_path / "include/zlib").exists()
    assert not (tmp_path / "lib/zlib").exists()


def test_remove_c_also_removes_generated_stub(tmp_path, monkeypatch) -> None:
    # A generated .pxd lives inside include/<name>/, so remove-c's existing
    # `rmtree(include/<name>)` cleans it up automatically -- no separate
    # bookkeeping needed for "has generated stubs".
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)

    def fake_generate(include_dir, name, header=None):
        output = include_dir / f"{name}.pxd"
        output.write_text("cdef extern from \"zlib.h\":\n    pass\n")
        return output

    monkeypatch.setattr(stubgen, "generate", fake_generate)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])
    assert (tmp_path / "include/zlib/zlib.pxd").is_file()

    result = runner.invoke(app, ["remove-c", "zlib"])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "include/zlib").exists()


def test_remove_c_keep_files(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    runner.invoke(app, ["add-c", "zlib", "--include", str(src_include)])

    result = runner.invoke(app, ["remove-c", "zlib", "--keep-files"])
    assert result.exit_code == 0, result.output
    assert Project.load(tmp_path).find_c_dependency("zlib") is None
    assert (tmp_path / "include/zlib").exists()


def test_remove_c_not_found_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["remove-c", "nonexistent"])
    assert result.exit_code != 0
