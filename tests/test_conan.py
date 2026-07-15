"""Unit tests for zyng.conan (install(), argv construction, error handling).

Hermetic: monkeypatches ``conan.subprocess.run`` to return canned
``CompletedProcess`` results shaped like real Conan 2.x output (verified
against a live ``conan install --format=json`` run), rather than spawning a
real ``conan`` process.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import List, Optional

import pytest

from zyng import conan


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

    conan.install("zlib/1.3.1", [], tmp_path / "deploy")

    assert len(calls) == 2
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

    conan.install("fmt/10.2.1", ["shared=False"], tmp_path / "deploy")

    argv = calls[-1]
    assert "-o" in argv
    assert argv[argv.index("-o") + 1] == "fmt/*:shared=False"


def test_install_resolves_include_lib_and_libraries(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["stdout"] = _graph_json(
        "zlib", "zlib/1.3.1", "/deploy/zlib/include", "/deploy/zlib/lib", ["z"]
    )

    package = conan.install("zlib/1.3.1", [], tmp_path / "deploy")

    assert package.include == Path("/deploy/zlib/include")
    assert package.lib == Path("/deploy/zlib/lib")
    assert package.libraries == ["z"]


def test_install_header_only_package_has_no_lib(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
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
                                "includedirs": ["/deploy/header_only/include"],
                                "libdirs": None,
                                "libs": None,
                            }
                        },
                    },
                }
            }
        }
    )

    package = conan.install("header_only/1.0", [], tmp_path / "deploy")

    assert package.include == Path("/deploy/header_only/include")
    assert package.lib is None
    assert package.libraries == []


def test_install_aggregates_libs_from_components(fake_conan_run, tmp_path: Path) -> None:
    # Regression test: some Conan recipes (e.g. real-world fmt/10.2.1) report
    # libs/system_libs on a component key rather than duplicating them onto
    # "root", which otherwise has root.libs == null.
    _, state = fake_conan_run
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
                                "includedirs": ["/deploy/fmt/include"],
                                "libdirs": ["/deploy/fmt/lib"],
                                "libs": None,
                                "system_libs": None,
                            },
                            "_fmt": {
                                "includedirs": ["/deploy/fmt/include"],
                                "libdirs": ["/deploy/fmt/lib"],
                                "libs": ["fmt"],
                                "system_libs": ["m"],
                            },
                        },
                    },
                }
            }
        }
    )

    package = conan.install("fmt/10.2.1", [], tmp_path / "deploy")

    assert package.include == Path("/deploy/fmt/include")
    assert package.lib == Path("/deploy/fmt/lib")
    assert package.libraries == ["fmt", "m"]


def test_install_raises_if_package_missing_from_graph(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["stdout"] = _graph_json("other", "other/1.0", "/x/include", "/x/lib", ["other"])

    with pytest.raises(RuntimeError, match="did not report a package named 'zlib'"):
        conan.install("zlib/1.3.1", [], tmp_path / "deploy")


def test_install_raises_on_bad_json(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["stdout"] = "not json"

    with pytest.raises(RuntimeError, match="could not parse"):
        conan.install("zlib/1.3.1", [], tmp_path / "deploy")


def test_install_raises_on_conan_failure(fake_conan_run, tmp_path: Path) -> None:
    _, state = fake_conan_run
    state["returncode"] = 1

    with pytest.raises(RuntimeError, match="failed"):
        conan.install("bogus/9.9.9", [], tmp_path / "deploy")


def test_install_detects_default_profile_on_fresh_conan_home(
    fake_conan_run, tmp_path: Path
) -> None:
    calls, state = fake_conan_run
    state["profiles"] = []  # fresh CONAN_HOME: no profiles exist yet
    state["stdout"] = _graph_json("zlib", "zlib/1.3.1", "/x/include", "/x/lib", ["z"])

    conan.install("zlib/1.3.1", [], tmp_path / "deploy")

    assert [c[1] for c in calls] == ["profile", "profile", "install"]
    assert calls[1][2] == "detect"


def test_install_skips_profile_detect_when_default_already_exists(
    fake_conan_run, tmp_path: Path
) -> None:
    calls, state = fake_conan_run
    state["profiles"] = ["default"]
    state["stdout"] = _graph_json("zlib", "zlib/1.3.1", "/x/include", "/x/lib", ["z"])

    conan.install("zlib/1.3.1", [], tmp_path / "deploy")

    assert [c[1] for c in calls] == ["profile", "install"]


def test_run_raises_clear_error_when_conan_missing(monkeypatch, tmp_path: Path) -> None:
    def fake_run(argv, cwd=None, check=True, stdout=None, text=None):
        raise FileNotFoundError()

    monkeypatch.setattr(conan.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="could not run conan"):
        conan.install("zlib/1.3.1", [], tmp_path / "deploy")
