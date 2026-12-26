"""Unit tests for zyng.conan (install(), argv construction, error handling).

Hermetic: monkeypatches ``conan.subprocess.run`` to return canned
``CompletedProcess`` results shaped like real Conan 2.x output (verified
against a live ``conan install --format=json`` run), rather than spawning a
real ``conan`` process.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import List, Optional

import pytest

from zyng import conan
from zyng.project import Project

PROJECT = Project(root=Path("/proj"), package="proj")


def _deployed(tmp_path: Path, name: str) -> "tuple[str, str]":
    """Create a deployed package's include/ and lib/ with one file each."""
    include, lib = tmp_path / name / "include", tmp_path / name / "lib"
    for directory, filename in ((include, f"{name}.h"), (lib, f"lib{name}.a")):
        directory.mkdir(parents=True)
        (directory / filename).touch()
    return str(include), str(lib)


@pytest.fixture(autouse=True)
def _pin_conan_executable(monkeypatch):
    """Pin CONAN to the bare name for deterministic argv assertions.

    zyng.conan.CONAN is resolved once at import time against sys.executable's
    directory (see zyng.toolexe.resolve) -- which, under 'uv run pytest',
    finds a real sibling 'conan' script (conan is now a project dependency
    of zyng itself) and resolves to an absolute path. Tests here only care
    about argv *shape*, not that resolution; toolexe's own tests cover the
    resolution logic itself.
    """
    monkeypatch.setattr(conan, "CONAN", "conan")


@pytest.fixture(autouse=True)
def _wrappers(monkeypatch):
    """Skip locating zig; wrapper scripts are covered by test_gitdep."""
    monkeypatch.setattr(
        conan.gitdep,
        "write_zig_wrappers",
        lambda project, dest, tools, target=None: {key: dest / f"zig{key}" for key in tools},
    )


def _graph_json(name: str, ref: str, include: str, lib: str, libs: List[str]) -> str:
    """Build a minimal ``conan install --format=json`` payload for one package."""
    return json.dumps(
        {
            "graph": {
                "nodes": {
                    "0": {"ref": "conanfile", "name": None},
                    "1": {
                        "ref": ref,
                        "name": name,
                        "cpp_info": {
                            "root": {
                                "includedirs": [include],
                                "libdirs": [lib],
                                "libs": libs,
                            }
                        },
                    },
                }
            }
        }
    )


@pytest.fixture
def fake_conan_run(monkeypatch):
    """Patch subprocess.run inside zyng.conan; returns a list of recorded argv.

    Answers ``conan profile list``/``conan profile detect`` (the preflight
    ``install()`` now runs via ``_ensure_default_profile()``) out of
    ``state["profiles"]``, defaulted to an existing "default" profile so
    that -- unless a test opts in via ``state["profiles"] = []`` -- the
    install-argv assertions below don't have to care about the preflight.
    """
    calls: List[List[str]] = []
    state = {"stdout": "", "returncode": 0, "profiles": ["default"]}

    def fake_run(argv, cwd=None, check=True, stdout=None, text=None):
        calls.append([str(a) for a in argv])
        if argv[1:3] == ["profile", "list"]:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(state["profiles"]))
        if argv[1:3] == ["profile", "detect"]:
            state["profiles"] = ["default"]
            return subprocess.CompletedProcess(argv, 0, stdout="")
        if state["returncode"] != 0 and check:
            raise subprocess.CalledProcessError(state["returncode"], argv)
        return subprocess.CompletedProcess(argv, state["returncode"], stdout=state["stdout"])

    monkeypatch.setattr(conan.subprocess, "run", fake_run)
    return calls, state


def test_install_builds_expected_argv(fake_conan_run, tmp_path: Path) -> None:
    calls, state = fake_conan_run
    state["stdout"] = _graph_json("zlib", "zlib/1.3.1", "/x/include", "/x/lib", ["z"])

    conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")

    argv = calls[-1]
    assert argv[:2] == ["conan", "install"]
    assert "--requires=zlib/1.3.1" in argv
    assert f"-of={tmp_path / 'deploy'}" in argv
    assert "--deployer=full_deploy" in argv
    assert "--build=missing" in argv
    assert "--format=json" in argv


def test_install_passes_options_scoped_to_package_name(fake_conan_run, tmp_path: Path) -> None:
    calls, state = fake_conan_run
    state["stdout"] = _graph_json("fmt", "fmt/10.2.1", "/x/include", "/x/lib", ["fmt"])

    conan.install(PROJECT, "fmt/10.2.1", ["shared=False"], tmp_path / "deploy")

    argv = calls[-1]
    assert "-o" in argv
    assert argv[argv.index("-o") + 1] == "fmt/*:shared=False"


def test_install_resolves_include_lib_and_libraries(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    include, lib = _deployed(tmp_path, "zlib")
    state["stdout"] = _graph_json("zlib", "zlib/1.3.1", include, lib, ["z"])

    package = conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")

    assert [p.name for p in package.include.iterdir()] == ["zlib.h"]
    assert [p.name for p in package.lib.iterdir()] == ["libzlib.a"]
    assert package.libraries == ["z"]


def test_install_header_only_package_has_no_lib(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    include, _lib = _deployed(tmp_path, "header_only")
    state["stdout"] = json.dumps(
        {
            "graph": {
                "nodes": {
                    "0": {"ref": "conanfile", "name": None},
                    "1": {
                        "ref": "header_only/1.0",
                        "name": "header_only",
                        "cpp_info": {
                            "root": {
                                "includedirs": [include],
                                "libdirs": None,
                                "libs": None,
                            }
                        },
                    },
                }
            }
        }
    )

    package = conan.install(PROJECT, "header_only/1.0", [], tmp_path / "deploy")

    assert [p.name for p in package.include.iterdir()] == ["header_only.h"]
    assert package.lib is None
    assert package.libraries == []


def test_install_aggregates_libs_from_components(fake_conan_run, tmp_path: Path) -> None:
    # Regression test: some Conan recipes (e.g. real-world fmt/10.2.1) report
    # libs/system_libs on a component key rather than duplicating them onto
    # "root", which otherwise has root.libs == null.
    _, state = fake_conan_run
    include, lib = _deployed(tmp_path, "fmt")
    state["stdout"] = json.dumps(
        {
            "graph": {
                "nodes": {
                    "0": {"ref": "conanfile", "name": None},
                    "1": {
                        "ref": "fmt/10.2.1",
                        "name": "fmt",
                        "cpp_info": {
                            "root": {
                                "includedirs": [include],
                                "libdirs": [lib],
                                "libs": None,
                                "system_libs": None,
                            },
                            "_fmt": {
                                "includedirs": [include],
                                "libdirs": [lib],
                                "libs": ["fmt"],
                                "system_libs": ["m"],
                            },
                        },
                    },
                }
            }
        }
    )

    package = conan.install(PROJECT, "fmt/10.2.1", [], tmp_path / "deploy")

    assert (package.include / "fmt.h").is_file()
    assert (package.lib / "libfmt.a").is_file()
    assert package.libraries == ["fmt", "m"]


def test_install_raises_if_package_missing_from_graph(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["stdout"] = _graph_json("other", "other/1.0", "/x/include", "/x/lib", ["other"])

    with pytest.raises(RuntimeError, match="did not report a package named 'zlib'"):
        conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")


def test_install_raises_on_bad_json(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["stdout"] = "not json"

    with pytest.raises(RuntimeError, match="could not parse"):
        conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")


def test_install_raises_on_conan_failure(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["returncode"] = 1

    with pytest.raises(RuntimeError, match="failed"):
        conan.install(PROJECT, "bogus/9.9.9", [], tmp_path / "deploy")


def test_install_detects_default_profile_on_fresh_conan_home(
    fake_conan_run, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(conan.sys, "platform", "darwin")
    calls, state = fake_conan_run
    state["profiles"] = []  # fresh CONAN_HOME: no profiles exist yet
    state["stdout"] = _graph_json("zlib", "zlib/1.3.1", "/x/include", "/x/lib", ["z"])

    conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")

    assert [c[1] for c in calls] == ["profile", "profile", "install"]
    assert calls[1][2] == "detect"


def test_install_skips_profile_detect_when_default_already_exists(
    fake_conan_run, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(conan.sys, "platform", "darwin")
    calls, state = fake_conan_run
    state["profiles"] = ["default"]
    state["stdout"] = _graph_json("zlib", "zlib/1.3.1", "/x/include", "/x/lib", ["z"])

    conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")

    assert [c[1] for c in calls] == ["profile", "install"]


def test_run_raises_clear_error_when_conan_missing(monkeypatch, tmp_path: Path) -> None:
    def fake_run(argv, cwd=None, check=True, stdout=None, text=None):
        raise FileNotFoundError()

    monkeypatch.setattr(conan.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="could not run conan"):
        conan.install(PROJECT, "zlib/1.3.1", [], tmp_path / "deploy")


def test_install_vendors_transitive_dependencies_but_not_build_tools(
    fake_conan_run, tmp_path: Path
) -> None:
    _, state = fake_conan_run

    def node(name: str, libs: List[str], context: str) -> dict:
        include, lib = _deployed(tmp_path, name)
        root = {"includedirs": [include], "libdirs": [lib], "libs": libs, "system_libs": ["m"]}
        return {"name": name, "context": context, "cpp_info": {"root": root}}

    nodes = {
        "1": node("libpng", ["png"], "host"),
        "2": node("zlib", ["z"], "host"),
        "3": node("cmake", ["cmake"], "build"),
    }
    state["stdout"] = json.dumps({"graph": {"nodes": nodes}})

    package = conan.install(PROJECT, "libpng/1.6.43", [], tmp_path / "deploy")

    assert {p.name for p in package.include.iterdir()} == {"libpng.h", "zlib.h"}
    assert {p.name for p in package.lib.iterdir()} == {"liblibpng.a", "libzlib.a"}
    assert package.libraries == ["png", "z", "m"]  # system libraries last


@pytest.mark.skipif(os.name == "nt", reason="the zig profile is Linux-only")
@pytest.mark.parametrize("cmake", [None, "/usr/bin/cmake"])
def test_linux_builds_with_zig_and_libcxx(
    fake_conan_run, tmp_path: Path, monkeypatch, cmake: Optional[str]
) -> None:
    calls, state = fake_conan_run
    monkeypatch.setattr(conan.sys, "platform", "linux")
    monkeypatch.setattr(conan.shutil, "which", lambda name: cmake)
    state["stdout"] = _graph_json("fmt", "fmt/10.2.1", "/x/include", "/x/lib", ["fmt"])

    conan.install(PROJECT, "fmt/10.2.1", [], tmp_path / "deploy")

    assert [c[1] for c in calls] == ["install"]  # needs no default profile
    host, build = (
        Path(next(a for a in calls[0] if a.startswith(flag))[len(flag) :]).read_text()
        for flag in ("-pr:h=", "-pr:b=")
    )
    for profile in (host, build):
        assert "compiler.libcxx=libc++" in profile
        assert '"cpp": "' + str(tmp_path / "deploy/wrappers/zigcxx") in profile
    # A missing cmake is fetched by Conan, but never to build cmake itself.
    assert ("[tool_requires]" in host) is (cmake is None)
    assert "[tool_requires]" not in build


def test_windows_builds_with_zig_and_ninja(fake_conan_run, tmp_path: Path, monkeypatch) -> None:
    calls, state = fake_conan_run
    monkeypatch.setattr(conan.sys, "platform", "win32")
    monkeypatch.setattr(conan.platform, "machine", lambda: "AMD64")
    state["stdout"] = _graph_json("fmt", "fmt/10.2.1", "/x/include", "/x/lib", ["fmt"])

    conan.install(PROJECT, "fmt/10.2.1", [], tmp_path / "deploy")

    profile = Path(next(a for a in calls[0] if a.startswith("-pr:h="))[6:]).read_text()
    for line in ("os=Windows", "arch=x86_64", "compiler.libcxx=libc++", "ninja/[>=1.11]"):
        assert line in profile
    assert "fPIC" not in profile
