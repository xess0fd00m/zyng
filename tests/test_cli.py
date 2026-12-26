"""CLI tests using Typer's CliRunner.

These are hermetic: every shell-out funnels through ``uvtool._run``, which we
monkeypatch to record argv/cwd/env instead of spawning real processes.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import List

import pytest
import tomlkit
from typer.testing import CliRunner

from zyng import builder, conan, gitdep, scaffold, stubgen, uvtool
from zyng.cli import _name_from_conan_ref, _name_from_git_url, _name_from_include_dir, app
from zyng.conan import ConanPackage
from zyng.gitdep import GitDependency
from zyng.project import Project

runner = CliRunner()

ALL_COMMANDS = [
    "init",
    "develop",
    "build",
    "publish",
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


def _stub(include_dir, name, skipped=0):
    module = stubgen.module_name(name)
    return stubgen.Stub(
        include_dir / f"{module}.pxd", module, f"{name}.h", ["go", "stop"], "go", skipped
    )


@pytest.fixture(autouse=True)
def stub_calls(monkeypatch):
    """Keep add-c from running zig to generate stubs; return the calls made."""
    calls = []

    def fake(zig, include_dir, name, header=None, target=None):
        calls.append((include_dir, name, header))
        stub = _stub(include_dir, name)
        stub.path.write_text("cdef extern from *:\n    pass\n")
        return stub

    monkeypatch.setattr(stubgen, "generate", fake)
    monkeypatch.setattr(gitdep, "zig_path", lambda project: "zig")
    return calls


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


SYNC = ["uv", "sync", "--no-install-project", "--inexact"]
COMPILE = ["uv", "run", "--no-sync", "python", "setup.py", "build_ext", "--inplace"]


def _argvs(calls) -> list:
    return [c["argv"] for c in calls]


def test_add_records_then_syncs_without_building_the_project(
    tmp_path, monkeypatch, recorder
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "rich"])
    assert result.exit_code == 0, result.output
    assert _argvs(recorder) == [["uv", "add", "--no-sync", "rich"], SYNC]
    assert recorder[0]["cwd"] == str(tmp_path.resolve())


def test_add_dev_appends_flag(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "--dev", "pytest", "ruff"])
    assert result.exit_code == 0, result.output
    assert recorder[0]["argv"] == ["uv", "add", "--no-sync", "--dev", "pytest", "ruff"]


def test_add_passes_git_url_straight_through(tmp_path, monkeypatch, recorder) -> None:
    # There is no add-git command in the basic rebuild -- a git-URL-looking
    # string is just uv's problem now.
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["add", "https://github.com/madler/zlib"])
    assert result.exit_code == 0, result.output
    assert recorder[0]["argv"] == ["uv", "add", "--no-sync", "https://github.com/madler/zlib"]


def _build_requires(root: Path) -> list:
    doc = tomlkit.parse((root / "pyproject.toml").read_text(encoding="utf-8"))
    return [str(r) for r in doc["build-system"]["requires"]]


def test_add_numpy_makes_it_a_build_requirement_before_syncing(
    tmp_path, monkeypatch, recorder
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    before = _build_requires(tmp_path)

    assert runner.invoke(app, ["add", "numpy"]).exit_code == 0
    assert _build_requires(tmp_path) == [*before, "numpy"]
    # a second add replaces the entry instead of repeating it
    assert runner.invoke(app, ["add", "NumPy>=2"]).exit_code == 0
    assert _build_requires(tmp_path) == [*before, "numpy>=2"]

    assert runner.invoke(app, ["remove", "numpy"]).exit_code == 0
    assert _build_requires(tmp_path) == before


def test_add_other_package_leaves_build_requirements_alone(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    before = _build_requires(tmp_path)
    assert runner.invoke(app, ["add", "numpydoc"]).exit_code == 0
    assert _build_requires(tmp_path) == before


def test_remove_dev_numpy_keeps_it_for_a_runtime_dependency(
    tmp_path, monkeypatch, recorder
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    doc["project"]["dependencies"].append("numpy>=2")
    doc["build-system"]["requires"].append("numpy>=2")
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")

    assert runner.invoke(app, ["remove", "--dev", "numpy"]).exit_code == 0
    assert "numpy>=2" in _build_requires(tmp_path)


def test_remove_builds_uv_remove_argv_and_uninstalls(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["remove", "rich"])
    assert result.exit_code == 0, result.output
    assert _argvs(recorder) == [
        ["uv", "remove", "--no-sync", "rich"],
        ["uv", "sync", "--no-install-project"],  # exact, so the package goes
    ]


# --- develop / run / test ----------------------------------------------------


def test_develop_syncs_then_compiles_in_place(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["develop"])
    assert result.exit_code == 0, result.output
    assert _argvs(recorder) == [SYNC, COMPILE]
    assert "CFLAGS" not in recorder[-1]["env"]


def test_develop_release_sets_o3_and_forces_a_recompile(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CFLAGS", "-DMINE")
    result = runner.invoke(app, ["develop", "--release"])
    assert result.exit_code == 0, result.output
    assert recorder[-1]["argv"] == [*COMPILE, "--force"]
    assert recorder[-1]["env"]["CFLAGS"] == "-O3 -DMINE"


def test_run_compiles_first_and_puts_src_on_the_path(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "already")
    result = runner.invoke(app, ["run", "python", "-c", "print(1)"])
    assert result.exit_code == 0, result.output
    assert _argvs(recorder)[:2] == [SYNC, COMPILE]
    assert recorder[-1]["argv"] == ["uv", "run", "--no-sync", "python", "-c", "print(1)"]
    src = str(tmp_path.resolve() / "src")
    assert recorder[-1]["env"]["PYTHONPATH"] == os.pathsep.join([src, "already"])


def test_run_no_build_and_leaves_the_commands_options_alone(
    tmp_path, monkeypatch, recorder
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["run", "--no-build", "tool", "--help", "--no-build"])
    assert result.exit_code == 0, result.output
    assert _argvs(recorder) == [["uv", "run", "--no-sync", "tool", "--help", "--no-build"]]


@pytest.mark.parametrize("command", [["run", "--no-build", "false"], ["test"]])
def test_run_and_test_propagate_the_exit_code(tmp_path, monkeypatch, command) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)

    def fake_run(argv, cwd=None, env=None, check=True, capture=False):
        if argv[-1] in ("false", "pytest"):
            raise subprocess.CalledProcessError(7, argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(uvtool, "_run", fake_run)
    assert runner.invoke(app, command).exit_code == 7


@pytest.mark.parametrize(
    "args",
    [["tests/foo.py"], ["-k", "nothing"], ["tests/foo.py", "-k", "somefilter", "-q"]],
)
def test_test_compiles_then_forwards_args(tmp_path, monkeypatch, recorder, args) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["test", *args])
    assert result.exit_code == 0, result.output
    assert _argvs(recorder) == [SYNC, COMPILE, ["uv", "run", "--no-sync", "pytest", *args]]


# --- build -------------------------------------------------------------------


@pytest.fixture
def fake_build_wheel(monkeypatch):
    calls: List[dict] = []

    def fake(project, **kwargs):
        calls.append(kwargs)
        wheel = project.root / "dist" / "demo-0.1.0-py3-none-any.whl"
        wheel.parent.mkdir(exist_ok=True)
        wheel.write_bytes(b"x" * 2048)
        return [wheel]

    monkeypatch.setattr(builder, "build_wheel", fake)
    return calls


def test_build_is_optimised_and_lists_files_with_sizes(
    tmp_path, monkeypatch, fake_build_wheel
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["build"])
    assert result.exit_code == 0, result.output
    assert fake_build_wheel == [
        {"release": True, "target": None, "pythons": [], "sdist": True}
    ]
    assert "dist/demo-0.1.0-py3-none-any.whl (2.0 KiB)" in result.output
    assert "not imported or tested" not in result.output


def test_build_options_reach_the_builder(tmp_path, monkeypatch, fake_build_wheel) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app,
        ["build", "--target", "aarch64-linux-gnu", "--python", "3.11", "--python", "3.12",
         "--no-sdist", "--debug"],
    )
    assert result.exit_code == 0, result.output
    assert fake_build_wheel == [
        {
            "release": False,
            "target": "aarch64-linux-gnu",
            "pythons": ["3.11", "3.12"],
            "sdist": False,
        }
    ]
    assert "not imported or tested" in result.output


def test_build_rejects_a_windows_target(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["build", "--target", "x86_64-windows-gnu"])
    assert result.exit_code == 1
    assert recorder == []


# --- publish -----------------------------------------------------------------


def _dist(root: Path, *names: str) -> None:
    (root / "dist").mkdir(exist_ok=True)
    for name in names:
        (root / "dist" / name).write_bytes(b"x")


WHEEL = "demo-0.1.0-cp311-cp311-manylinux_2_28_x86_64.whl"
SDIST = "demo-0.1.0.tar.gz"


def _published(calls) -> list:
    return [c["argv"] for c in calls if c["argv"][:2] == ["uv", "publish"]]


def test_publish_takes_only_this_projects_current_version(
    tmp_path, monkeypatch, recorder
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(
        tmp_path,
        WHEEL,
        SDIST,
        "demo-0.0.9.tar.gz",
        "demo-0.1.0.post1.tar.gz",
        "other-0.1.0.tar.gz",
        "notes.txt",
    )
    result = runner.invoke(app, ["publish", "--yes"])
    assert result.exit_code == 0, result.output
    dist = tmp_path.resolve() / "dist"
    assert _published(recorder) == [["uv", "publish", str(dist / WHEEL), str(dist / SDIST)]]
    assert "PyPI" in result.output


@pytest.mark.parametrize("stale", [(), ("demo-0.0.9.tar.gz",)])
def test_publish_without_files_says_to_build(tmp_path, monkeypatch, recorder, stale) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(tmp_path, *stale)
    result = runner.invoke(app, ["publish", "--yes"])
    assert result.exit_code == 1
    assert "zyng build" in result.output
    assert recorder == []


def test_publish_refuses_files_older_than_the_sources(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(tmp_path, WHEEL, SDIST)
    later = (tmp_path / "dist" / WHEEL).stat().st_mtime + 10
    # An in-place build after 'zyng build' is not a source change ...
    extension = tmp_path / "src/demo/_core.so"
    extension.touch()
    os.utime(extension, (later, later))
    assert runner.invoke(app, ["publish", "--dry-run"]).exit_code == 0
    # ... an edit is.
    os.utime(tmp_path / "src/demo/_core.pyx", (later, later))
    recorder.clear()
    result = runner.invoke(app, ["publish", "--yes"])
    assert result.exit_code == 1
    assert "_core.pyx changed" in result.output
    assert _published(recorder) == []


def test_publish_refuses_bare_linux_wheels(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(tmp_path, "demo-0.1.0-cp311-cp311-linux_x86_64.whl")
    result = runner.invoke(app, ["publish", "--yes"])
    assert result.exit_code == 1
    assert "linux_*" in result.output
    assert recorder == []


@pytest.mark.parametrize("answer, uploads", [("n\n", 0), ("\n", 0), ("y\n", 1)])
def test_publish_asks_before_uploading(tmp_path, monkeypatch, recorder, answer, uploads) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(tmp_path, SDIST)
    result = runner.invoke(app, ["publish"], input=answer)
    assert result.exit_code == (0 if uploads else 1), result.output
    assert len(_published(recorder)) == uploads


def test_publish_dry_run_and_url_without_credentials_in_output(
    tmp_path, monkeypatch, recorder
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(tmp_path, SDIST)
    url = "https://user:s3cret@example.invalid/legacy/"
    result = runner.invoke(app, ["publish", "--dry-run", "--publish-url", url])
    assert result.exit_code == 0, result.output
    assert _published(recorder)[0][2:5] == ["--publish-url", url, "--dry-run"]
    assert "https://example.invalid/legacy/" in result.output
    assert "s3cret" not in result.output


def test_publish_shows_the_url_configured_for_uv(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UV_PUBLISH_URL", raising=False)
    pyproject = tmp_path / "pyproject.toml"
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    doc["tool"]["uv"]["publish-url"] = "https://example.invalid/upload/"
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")
    _dist(tmp_path, SDIST)
    result = runner.invoke(app, ["publish", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "https://example.invalid/upload/" in result.output
    assert "PyPI (" not in result.output


def test_publish_index_and_failure_exit_code(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _dist(tmp_path, SDIST)
    seen = []

    def fake_run(argv, cwd=None, env=None, check=True, capture=False):
        seen.append([str(a) for a in argv])
        raise subprocess.CalledProcessError(2, argv)

    monkeypatch.setattr(uvtool, "_run", fake_run)
    result = runner.invoke(app, ["publish", "--yes", "--index", "testpypi"])
    assert result.exit_code == 2
    assert seen[0][:4] == ["uv", "publish", "--index", "testpypi"]
    assert "index 'testpypi'" in result.output


# --- clean -------------------------------------------------------------------


def test_clean_removes_artifacts(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    generated = "/* Generated by Cython 3.1.0 */\n"
    paths = [
        "build/cython/x.c",
        "dist/demo-0.1.0.tar.gz",
        "demo.egg-info/PKG-INFO",
        "src/demo.egg-info/PKG-INFO",
        "src/demo/_core.c",
        "src/demo/sub/_extra.cpp",
        "src/demo/_core.cpython-314-x86_64-linux-gnu.so",
    ]
    for rel in paths:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(generated)
    result = runner.invoke(app, ["clean"])
    assert result.exit_code == 0, result.output
    assert [rel for rel in paths if (tmp_path / rel).exists()] == []
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / "dist").exists()


def test_clean_keeps_hand_written_c_and_never_follows_links(tmp_path, monkeypatch) -> None:
    root = tmp_path / "project"
    _make_project(root)
    monkeypatch.chdir(root)
    (root / "src/demo/helper.c").write_text("/* mine */\nint x;\n")
    (root / "src/demo/helper.cpp").write_text("")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (root / "dist").symlink_to(outside, target_is_directory=True)
    result = runner.invoke(app, ["clean"])
    assert result.exit_code == 0, result.output
    assert (root / "src/demo/helper.c").exists()
    assert (root / "src/demo/helper.cpp").exists()
    assert not (root / "dist").exists()
    assert (outside / "keep.txt").exists()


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


# --- init / new --------------------------------------------------------------


@pytest.mark.parametrize("command", ["init", "new"])
def test_init_syncs_and_compiles_with_the_shared_zig(
    tmp_path, monkeypatch, recorder, command
) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, [command, "demo", "--no-git"])
    assert result.exit_code == 0, result.output
    assert any(a[:2] == ["uv", "venv"] for a in _argvs(recorder))
    assert any(a[:3] == ["uv", "tool", "install"] for a in _argvs(recorder))
    assert _argvs(recorder)[-2:] == [SYNC, COMPILE]
    assert recorder[-1]["env"]["ZYNG_ZIG"].endswith(("zig", "zig.exe"))
    pyproject = (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")
    assert "vendor-zig = false" in pyproject
    assert '"ziglang' not in pyproject.split("[dependency-groups]")[1]
    assert "compiled the extension" in result.output


def test_init_prints_the_next_commands(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["init", "my demo", "--no-git"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-4:] == [
        "  cd 'my demo'",
        "  zyng test",
        "  zyng build",
        "  zyng publish",
    ]
    assert (tmp_path / "my demo" / "src" / "my_demo" / "_core.pyx").is_file()
    assert 'name = "my-demo"' in (tmp_path / "my demo" / "pyproject.toml").read_text()


def test_init_in_the_current_directory(tmp_path, monkeypatch, recorder) -> None:
    root = tmp_path / "Here Now"
    (root / "docs").mkdir(parents=True)
    (root / ".venv").mkdir()
    monkeypatch.chdir(root)
    result = runner.invoke(app, ["init", "--no-git"])
    assert result.exit_code == 0, result.output
    assert 'name = "Here-Now"' in (root / "pyproject.toml").read_text()
    assert (root / "src" / "here_now" / "_core.pyx").is_file()
    assert "cd " not in result.output
    assert not any(a[:2] == ["uv", "venv"] for a in _argvs(recorder))  # keeps .venv


@pytest.mark.parametrize("existing", ["README.md", "lib/.gitkeep", "tests/test_core.py"])
def test_init_in_place_never_overwrites(tmp_path, monkeypatch, recorder, existing) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / existing).parent.mkdir(exist_ok=True)
    (tmp_path / existing).write_text("mine")
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 1
    assert existing in result.output
    assert (tmp_path / existing).read_text() == "mine"
    assert not (tmp_path / "pyproject.toml").exists()
    assert recorder == []


@pytest.mark.parametrize("command", [["init", "demo"], ["new", "demo"]])
def test_init_refuses_a_non_empty_directory(tmp_path, monkeypatch, recorder, command) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "mine.txt").write_text("mine")
    assert runner.invoke(app, command).exit_code == 1
    assert recorder == []


def test_new_requires_a_name(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["new"]).exit_code != 0
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("repo_marker", [True, False])
def test_init_runs_git_init_only_outside_a_repo(
    tmp_path, monkeypatch, recorder, repo_marker
) -> None:
    monkeypatch.chdir(tmp_path)
    if repo_marker:
        (tmp_path / ".git").write_text("gitdir: elsewhere\n")  # as in a worktree
    else:
        # tmp_path itself may sit inside a repository on a developer's machine.
        if any((d / ".git").exists() for d in tmp_path.parents):
            pytest.skip("temporary directory is inside a git repository")
    result = runner.invoke(app, ["init", "demo", "--no-sync"])
    assert result.exit_code == 0, result.output
    assert (["git", "init", "-q"] in _argvs(recorder)) is not repo_marker


def test_init_vendor_zig_flag_pins_project_dependency(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["init", "demo", "--no-git", "--vendor-zig"])
    assert result.exit_code == 0, result.output

    pyproject = (tmp_path / "demo" / "pyproject.toml").read_text(encoding="utf-8")
    assert "vendor-zig = true" in pyproject
    assert '"ziglang>=0.13"' in pyproject.split("[dependency-groups]")[1]

    # vendored mode never needs the shared uv-tool install
    assert not any(a[:3] == ["uv", "tool", "install"] for a in _argvs(recorder))
    assert recorder[-1]["argv"] == COMPILE
    assert "ZYNG_ZIG" not in recorder[-1]["env"]


def test_init_no_sync_only_renders(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["init", "demo", "--no-git", "--no-sync"])
    assert result.exit_code == 0, result.output
    assert recorder == [], "no `uv venv`/`uv sync` calls expected with --no-sync"
    assert (tmp_path / "demo" / "pyproject.toml").is_file()
    assert (tmp_path / "demo" / "src" / "demo" / "_core.pyx").is_file()
    assert "compiled the extension" not in result.output


def test_info_runs_in_project(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0, result.output
    assert "demo" in result.output
    assert "package" in result.output
    assert "_core" in result.output
    assert "zig binary" in result.output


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


@pytest.fixture
def with_dep(tmp_path, monkeypatch):
    """A project whose directory is current, and the add-c call for a library."""
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    src_include, _ = _fake_c_dep(tmp_path, name="zlib", with_lib=False)
    return ["add-c", "zlib", "--include", str(src_include)]


def _boom(*args, **kwargs):
    raise RuntimeError("ambiguous headers")


def test_add_c_generates_stubs_and_shows_the_import(tmp_path, with_dep, stub_calls) -> None:
    result = runner.invoke(app, with_dep)
    assert result.exit_code == 0, result.output
    assert stub_calls == [(tmp_path / "include/zlib", "zlib", None)]
    assert "from zlib cimport go" in result.output
    assert "cannot express" not in result.output


def test_add_c_header_option_and_unimportable_names(tmp_path, with_dep, stub_calls) -> None:
    with_dep[1] = "my-lib"
    result = runner.invoke(app, [*with_dep, "--header", "sub/x.h"])
    assert result.exit_code == 0, result.output
    assert stub_calls[0][2] == tmp_path / "include/my-lib/sub/x.h"
    assert "from my_lib cimport go" in result.output


def test_add_c_stub_failure_is_a_warning(tmp_path, with_dep, monkeypatch) -> None:
    monkeypatch.setattr(stubgen, "generate", _boom)
    result = runner.invoke(app, with_dep)
    assert result.exit_code == 0, result.output  # the library itself was added
    combined = result.output + (result.stderr if _has_stderr(result) else "")
    assert "warning" in combined and "ambiguous headers" in combined
    assert Project.load(tmp_path).find_c_dependency("zlib") is not None


def test_gen_stubs(tmp_path, with_dep, stub_calls, monkeypatch) -> None:
    runner.invoke(app, with_dep)
    stub_calls.clear()
    include = tmp_path / "include/zlib"
    assert runner.invoke(app, ["gen-stubs", "zlib"]).exit_code == 0
    assert runner.invoke(app, ["gen-stubs", "zlib", "--header", "zlib.h"]).exit_code == 0
    assert stub_calls == [(include, "zlib", None), (include, "zlib", include / "zlib.h")]

    monkeypatch.setattr(stubgen, "generate", lambda *a, **k: _stub(include, "zlib", skipped=3))
    assert "3 declarations" in runner.invoke(app, ["gen-stubs", "zlib"]).output
    monkeypatch.setattr(stubgen, "generate", _boom)
    assert runner.invoke(app, ["gen-stubs", "zlib"]).exit_code == 1
    assert runner.invoke(app, ["gen-stubs", "nonexistent"]).exit_code == 1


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

    def fake_fetch_and_build(project, url, rev, build, clone_dir, install_dir, target=None, cmake_options=()):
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

    def fake_fetch_and_build(project, url, rev, build, clone_dir, install_dir, target=None, cmake_options=()):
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

    def fake_fetch_and_build(project, url, rev, build, clone_dir, install_dir, target=None, cmake_options=()):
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
    assert "only cross-builds for Linux" in normalized_output
    assert "zyng build --target" not in normalized_output


def test_add_c_git_linux_target_suggests_cross_build(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = _fake_git_result(tmp_path, name="mylib")
    monkeypatch.setattr(gitdep, "fetch_and_build", lambda *a, **kw: result)

    cmd_result = runner.invoke(
        app,
        ["add-c", "--git", "https://example.com/mylib", "--target", "aarch64-linux-gnu"],
    )
    assert cmd_result.exit_code == 0, cmd_result.output
    assert "zyng build --target aarch64-linux-gnu" in " ".join(cmd_result.output.split())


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

    def boom(project, url, rev, build, clone_dir, install_dir, target=None, cmake_options=()):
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


def test_add_c_cmake_options_are_passed_and_recorded(tmp_path, monkeypatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "built").mkdir()
    seen = {}

    def fake(*args, **kwargs):
        seen.update(kwargs)
        return gitdep.GitDependency(include=tmp_path / "built", lib=None, build_recipe="cmake")

    monkeypatch.setattr(gitdep, "fetch_and_build", fake)
    args = ["add-c", "--git", "https://example.com/mylib", "--cmake-option", "TESTS=OFF"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert seen["cmake_options"] == ["TESTS=OFF"]
    assert Project.load(tmp_path).c_dependencies[0].source.options == ["TESTS=OFF"]

    result = runner.invoke(app, ["add-c", "zlib/1.3.1", "--cmake-option", "TESTS=OFF"])
    assert result.exit_code == 1
    assert "only applies with --git" in result.output


# --- .pyi generation ---------------------------------------------------------


def test_pyi_follows_the_pyx(tmp_path, monkeypatch, recorder, stub_calls) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["init", "demo", "--no-sync", "--no-git"])
    assert result.exit_code == 0, result.output
    project = tmp_path / "demo"
    monkeypatch.chdir(project)
    source, stub = project / "src/demo/_core.pyx", project / "src/demo/_core.pyi"
    assert "def hello() -> str" in stub.read_text()

    include = tmp_path / "lib_include"
    include.mkdir()
    (include / "x.h").write_text("")
    commands = [
        ["develop"],
        ["run", "python", "-V"],
        ["test"],
        ["add-c", "x", "--include", str(include)],
    ]
    for number, command in enumerate(commands):
        source.write_text(f"def f{number}(int a): return a\n")
        result = runner.invoke(app, command)
        assert result.exit_code == 0, result.output
        assert f"def f{number}(a: int) -> Any: ..." in stub.read_text(), command
        assert "_core.pyi" in result.output

    stub.write_text("def mine() -> int: ...\n")
    result = runner.invoke(app, ["develop"])
    assert "written by hand" in result.output
    assert stub.read_text() == "def mine() -> int: ...\n"


def test_unreadable_pyx_only_warns(tmp_path, monkeypatch, recorder) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src/demo/_core.pyx").write_text("def broken(:\n")
    result = runner.invoke(app, ["develop"])
    assert result.exit_code == 0, result.output  # here the compiler is faked
    assert not (tmp_path / "src/demo/_core.pyi").exists()
