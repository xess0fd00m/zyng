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

from zang import gitdeps, scaffold, uvtool
from zang.cli import app

runner = CliRunner()

ALL_COMMANDS = [
    "new",
    "init",
    "build",
    "add",
    "remove",
    "add-c",
    "remove-c",
    "add-git",
    "remove-git",
    "run",
    "test",
    "clean",
    "info",
]


@pytest.fixture
def recorder(monkeypatch):
    """Patch uvtool._run to capture calls without spawning processes."""
    calls: List[dict] = []

    def fake_run(argv, cwd=None, env=None, check=True, capture=False):
        calls.append(
            {
                "argv": [str(a) for a in argv],
                "cwd": str(cwd) if cwd is not None else None,
                "env": dict(env) if env is not None else None,
            }
        )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(uvtool, "_run", fake_run)
    return calls


def _make_project(tmp_path: Path) -> Path:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    return tmp_path


# --- help / command surface -------------------------------------------------


def test_root_help_lists_all_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ALL_COMMANDS:
        assert cmd in result.output, f"{cmd} missing from --help"


def test_no_args_prints_help_non_error() -> None:
    # Acceptance Goal 1: bare `zang` prints help as a non-error (exit 0) via the
    # invoke_without_command callback (P3 fix).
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
        ["add-c", "zlib/1.3.1"],
        ["remove-c", "zlib/1.3.1"],
        ["add-git", "https://github.com/madler/zlib"],
        ["remove-git", "zlib"],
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
    assert "Not inside a zang project" in combined or "Error" in combined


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


def test_add_rejects_git_url(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "https://github.com/madler/zlib"])
    assert result.exit_code == 1
    assert "zang add-git" in result.output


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
    # Positional (non-option) extra args ARE forwarded correctly.
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["test", "tests/foo.py"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == ["uv", "run", "pytest", "tests/foo.py"]


def test_test_forwards_option_args(tmp_path, monkeypatch, recorder) -> None:
    # P2 fix: `test` now has context_settings(ignore_unknown_options) + ctx, so
    # option-style extra args (e.g. -k NAME) forward through to pytest.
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
    assert last["argv"] == ["uv", "run", "python", "setup.py", "build_ext", "--inplace"]
    # zig compiler env must be supplied to the build subprocess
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


def test_add_c_invalid_reference_errors(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add-c", "not-a-valid-ref"])
    assert result.exit_code != 0
    assert recorder == []


def test_clean_removes_artifacts(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    # create fake artefacts
    (tmp_path / "build").mkdir()
    (tmp_path / ".zang").mkdir()
    (tmp_path / "src/demo/_core.c").write_text("/* generated */\n")
    so = tmp_path / "src/demo/_core.cpython-314-x86_64-linux-gnu.so"
    so.write_bytes(b"\x7fELF")
    result = runner.invoke(app, ["clean"])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / ".zang").exists()
    assert not (tmp_path / "src/demo/_core.c").exists()
    assert not so.exists()


def test_new_passes_zig_env_to_uv_sync(tmp_path, monkeypatch, recorder) -> None:
    # Observation-A fix: the editable-install compile during `uv sync` must use
    # zig, so `new` passes builder.zig_env() to the sync subprocess.
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["new", "demo", "--no-git"])
    assert result.exit_code == 0, result.output
    sync_calls = [c for c in recorder if c["argv"][:2] == ["uv", "sync"]]
    assert sync_calls, "expected a `uv sync` call"
    env = sync_calls[-1]["env"]
    assert env is not None and env.get("CC") == "python -m ziglang cc", env


def test_info_runs_in_project(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0, result.output
    assert "demo" in result.output
    assert "package" in result.output


# ---------------------------------------------------------------------------
# add-git / remove-git
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_gitdeps_install(monkeypatch):
    """Patch gitdeps.install to skip actual cloning/building."""
    from zang import gitdeps as gd

    monkeypatch.setattr(gd, "install", lambda project: gd.Flags())


def test_add_git_valid_url_writes_pyproject(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add-git", "https://github.com/madler/zlib", "--tag", "v1.3.1"])
    assert result.exit_code == 0, result.output
    deps = gitdeps.load_git_deps(_project(tmp_path))
    assert len(deps) == 1
    assert deps[0].name == "zlib"
    assert deps[0].url == "https://github.com/madler/zlib"
    assert deps[0].tag == "v1.3.1"


def test_add_git_custom_name(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app, ["add-git", "https://github.com/madler/zlib", "--name", "mylib"]
    )
    assert result.exit_code == 0, result.output
    deps = gitdeps.load_git_deps(_project(tmp_path))
    assert deps[0].name == "mylib"


def test_add_git_ref_option(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app, ["add-git", "https://github.com/madler/zlib", "--ref", "develop"]
    )
    assert result.exit_code == 0, result.output
    deps = gitdeps.load_git_deps(_project(tmp_path))
    assert deps[0].ref == "develop"
    assert deps[0].tag is None


def test_add_git_invalid_url_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add-git", "not-a-url"])
    assert result.exit_code != 0
    assert "Error" in result.output or (result.stderr and "Error" in result.stderr)


def test_add_git_duplicate_name_errors(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner.invoke(app, ["add-git", "https://github.com/madler/zlib"])
    result = runner.invoke(app, ["add-git", "https://github.com/madler/zlib"])
    assert result.exit_code != 0


def test_add_git_runs_autopxd_when_available(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    from zang import autopxd as apxd

    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    pxd_path = tmp_path / "src" / "demo" / "zlib.pxd"
    monkeypatch.setattr(apxd, "is_available", lambda: True)
    monkeypatch.setattr(apxd, "generate", lambda project, lib_name, include_dirs: pxd_path)
    result = runner.invoke(app, ["add-git", "https://github.com/madler/zlib"])
    assert result.exit_code == 0, result.output
    assert "zlib.pxd" in result.output


def test_add_git_no_autopxd_flag_skips_generation(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    from zang import autopxd as apxd

    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    called = []
    monkeypatch.setattr(apxd, "is_available", lambda: True)
    monkeypatch.setattr(apxd, "generate", lambda *a, **kw: called.append(1) or None)
    result = runner.invoke(app, ["add-git", "https://github.com/madler/zlib", "--no-autopxd"])
    assert result.exit_code == 0, result.output
    assert not called


def test_add_git_reverts_on_install_failure(tmp_path, monkeypatch) -> None:
    from zang import gitdeps as gd

    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gd, "install", lambda p: (_ for _ in ()).throw(RuntimeError("clone failed")))
    original = (tmp_path / "pyproject.toml").read_text()
    result = runner.invoke(app, ["add-git", "https://github.com/madler/zlib"])
    assert result.exit_code != 0
    assert (tmp_path / "pyproject.toml").read_text() == original


def test_remove_git_removes_dep(tmp_path, monkeypatch, fake_gitdeps_install) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner.invoke(app, ["add-git", "https://github.com/madler/zlib"])
    result = runner.invoke(app, ["remove-git", "zlib"])
    assert result.exit_code == 0, result.output
    deps = gitdeps.load_git_deps(_project(tmp_path))
    assert deps == []


def test_remove_git_not_found_errors(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["remove-git", "nonexistent"])
    assert result.exit_code != 0


def test_add_git_outside_project_errors(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add-git", "https://github.com/madler/zlib"])
    assert result.exit_code != 0


def test_remove_git_outside_project_errors(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["remove-git", "zlib"])
    assert result.exit_code != 0


def _project(root: Path):
    """Load a Project from a path without subprocess."""
    from zang.project import Project

    return Project.load(root)
