"""Unit tests for zang.gitdeps (hermetic — no network, no subprocess)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zang import gitdeps, scaffold
from zang.gitdeps import Flags, GitDep
from zang.project import Project


def _make_project(tmp_path: Path) -> Project:
    scaffold.render_project(tmp_path, name="demo", python="3.11")
    return Project.load(tmp_path)


# ---------------------------------------------------------------------------
# is_valid_git_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/madler/zlib",
        "https://github.com/madler/zlib.git",
        "http://github.com/madler/zlib",
        "git://github.com/madler/zlib.git",
        "ssh://git@github.com/madler/zlib.git",
        "git@github.com:madler/zlib.git",
        "git@github.com:org/repo",
    ],
)
def test_valid_git_urls(url: str) -> None:
    assert gitdeps.is_valid_git_url(url), f"expected valid: {url}"


@pytest.mark.parametrize(
    "url",
    [
        "zlib/1.3.1",          # Conan ref, not a URL
        "not-a-url",
        "/local/path",
        "C:\\Windows\\path",
        "",
        "ftp://example.com/repo",
    ],
)
def test_invalid_git_urls(url: str) -> None:
    assert not gitdeps.is_valid_git_url(url), f"expected invalid: {url}"


# ---------------------------------------------------------------------------
# name_from_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://github.com/madler/zlib", "zlib"),
        ("https://github.com/madler/zlib.git", "zlib"),
        ("git@github.com:madler/zlib.git", "zlib"),
        ("https://github.com/org/my-lib.git", "my-lib"),
        ("https://example.com/repo/", "repo"),
        ("git@host:path/deep/thing", "thing"),
    ],
)
def test_name_from_url(url: str, expected: str) -> None:
    assert gitdeps.name_from_url(url) == expected


# ---------------------------------------------------------------------------
# load_git_deps — empty project
# ---------------------------------------------------------------------------


def test_load_git_deps_empty(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    assert gitdeps.load_git_deps(project) == []


# ---------------------------------------------------------------------------
# add_git_dep / load_git_deps round-trip
# ---------------------------------------------------------------------------


def test_add_and_load_single_dep(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    dep = GitDep(name="zlib", url="https://github.com/madler/zlib", tag="v1.3.1")
    gitdeps.add_git_dep(project, dep)

    loaded = gitdeps.load_git_deps(project)
    assert len(loaded) == 1
    assert loaded[0].name == "zlib"
    assert loaded[0].url == "https://github.com/madler/zlib"
    assert loaded[0].tag == "v1.3.1"
    assert loaded[0].ref is None


def test_add_dep_with_ref(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    dep = GitDep(name="mylib", url="https://github.com/org/mylib", ref="main")
    gitdeps.add_git_dep(project, dep)

    loaded = gitdeps.load_git_deps(project)
    assert loaded[0].ref == "main"
    assert loaded[0].tag is None


def test_add_multiple_deps(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gitdeps.add_git_dep(project, GitDep("zlib", "https://github.com/madler/zlib", tag="v1.3.1"))
    gitdeps.add_git_dep(project, GitDep("json-c", "https://github.com/json-c/json-c"))

    loaded = gitdeps.load_git_deps(project)
    assert len(loaded) == 2
    assert loaded[0].name == "zlib"
    assert loaded[1].name == "json-c"


def test_add_dep_preserves_existing_toml_content(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    original = project.pyproject_path.read_text()
    assert "[tool.zang]" in original  # sanity

    gitdeps.add_git_dep(project, GitDep("zlib", "https://github.com/madler/zlib"))

    updated = project.pyproject_path.read_text()
    # The original [tool.zang] fields must still be present.
    assert 'package = "demo"' in updated
    assert "git_deps" in updated


# ---------------------------------------------------------------------------
# remove_git_dep
# ---------------------------------------------------------------------------


def test_remove_dep_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gitdeps.add_git_dep(project, GitDep("zlib", "https://github.com/madler/zlib"))
    found = gitdeps.remove_git_dep(project, "zlib")
    assert found is True
    assert gitdeps.load_git_deps(project) == []


def test_remove_dep_not_found(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    found = gitdeps.remove_git_dep(project, "nonexistent")
    assert found is False


def test_remove_dep_leaves_others(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gitdeps.add_git_dep(project, GitDep("zlib", "https://github.com/madler/zlib"))
    gitdeps.add_git_dep(project, GitDep("json-c", "https://github.com/json-c/json-c"))
    gitdeps.remove_git_dep(project, "zlib")

    remaining = gitdeps.load_git_deps(project)
    assert len(remaining) == 1
    assert remaining[0].name == "json-c"


def test_remove_dep_cleans_work_dir(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gitdeps.add_git_dep(project, GitDep("zlib", "https://github.com/madler/zlib"))

    # Simulate a build artefact directory.
    dep_dir = project.root / gitdeps.GIT_WORK_DIR / "zlib"
    dep_dir.mkdir(parents=True)
    (dep_dir / "install").mkdir()

    gitdeps.remove_git_dep(project, "zlib")
    assert not dep_dir.exists()


# ---------------------------------------------------------------------------
# load_flags / _write_flags
# ---------------------------------------------------------------------------


def test_load_flags_missing_file(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    flags = gitdeps.load_flags(project)
    assert flags.include_dirs == []
    assert flags.library_dirs == []
    assert flags.libraries == []


def test_load_flags_roundtrip(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    original = Flags(
        include_dirs=["/tmp/zlib/install/include"],
        library_dirs=["/tmp/zlib/install/lib"],
        libraries=["z"],
    )
    gitdeps._write_flags(project, original)
    loaded = gitdeps.load_flags(project)
    assert loaded.include_dirs == original.include_dirs
    assert loaded.library_dirs == original.library_dirs
    assert loaded.libraries == original.libraries


# ---------------------------------------------------------------------------
# flags_to_env
# ---------------------------------------------------------------------------


def test_flags_to_env_populated(tmp_path: Path) -> None:
    import os

    flags = Flags(
        include_dirs=["/a/include", "/b/include"],
        library_dirs=["/a/lib"],
        libraries=["z", "m"],
    )
    env = gitdeps.flags_to_env(flags)
    assert env["ZANG_INCLUDE_DIRS"] == os.pathsep.join(["/a/include", "/b/include"])
    assert env["ZANG_LIBRARY_DIRS"] == "/a/lib"
    assert env["ZANG_LIBRARIES"] == os.pathsep.join(["z", "m"])


def test_flags_to_env_empty() -> None:
    env = gitdeps.flags_to_env(Flags())
    assert env["ZANG_INCLUDE_DIRS"] == ""
    assert env["ZANG_LIBRARY_DIRS"] == ""
    assert env["ZANG_LIBRARIES"] == ""


# ---------------------------------------------------------------------------
# _collect_install_flags / _collect_header_only_flags
# ---------------------------------------------------------------------------


def test_collect_install_flags(tmp_path: Path) -> None:
    install = tmp_path / "install"
    inc = install / "include"
    lib = install / "lib"
    inc.mkdir(parents=True)
    lib.mkdir(parents=True)
    (lib / "libz.a").write_bytes(b"")
    (lib / "libm.a").write_bytes(b"")

    flags = Flags()
    gitdeps._collect_install_flags(install, flags)

    assert str(inc) in flags.include_dirs
    assert str(lib) in flags.library_dirs
    assert "z" in flags.libraries
    assert "m" in flags.libraries


def test_collect_install_flags_no_statics_skips_libdir(tmp_path: Path) -> None:
    install = tmp_path / "install"
    lib = install / "lib"
    lib.mkdir(parents=True)
    (lib / "libz.so").write_bytes(b"")  # shared only — skip

    flags = Flags()
    gitdeps._collect_install_flags(install, flags)

    assert flags.library_dirs == []
    assert flags.libraries == []


def test_collect_install_flags_deduplicates(tmp_path: Path) -> None:
    install = tmp_path / "install"
    inc = install / "include"
    lib = install / "lib"
    inc.mkdir(parents=True)
    lib.mkdir(parents=True)
    (lib / "libz.a").write_bytes(b"")

    flags = Flags(
        include_dirs=[str(inc)],
        library_dirs=[str(lib)],
        libraries=["z"],
    )
    gitdeps._collect_install_flags(install, flags)

    assert flags.include_dirs.count(str(inc)) == 1
    assert flags.library_dirs.count(str(lib)) == 1
    assert flags.libraries.count("z") == 1


def test_collect_header_only_with_include_subdir(tmp_path: Path) -> None:
    (tmp_path / "include").mkdir()
    flags = Flags()
    gitdeps._collect_header_only_flags(tmp_path, flags)
    assert str(tmp_path / "include") in flags.include_dirs


def test_collect_header_only_fallback_to_root(tmp_path: Path) -> None:
    flags = Flags()
    gitdeps._collect_header_only_flags(tmp_path, flags)
    assert str(tmp_path) in flags.include_dirs


_WRAPPERS = {"c": "cc", "cpp": "c++", "ar": "ar", "ranlib": "ranlib"}


def test_build_autotools_returns_false_without_configure_source(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    result = gitdeps._build_autotools(src_dir, tmp_path / "install", _WRAPPERS)
    assert result is False


@pytest.mark.parametrize("marker", ["configure.ac", "configure.in"])
def test_build_autotools_bootstraps_when_only_configure_source_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / marker).write_text("")

    calls: list = []
    monkeypatch.setattr(gitdeps.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run_cmd(argv, cwd=None, env=None):
        calls.append([str(a) for a in argv])
        if argv[0] == "autoreconf":
            (src_dir / "configure").write_text("#!/bin/sh\n")
            (src_dir / "configure").chmod(0o755)

    monkeypatch.setattr(gitdeps, "_run_cmd", fake_run_cmd)

    result = gitdeps._build_autotools(src_dir, tmp_path / "install", _WRAPPERS)

    assert result is True
    assert calls[0] == ["autoreconf", "-fi"]
    assert calls[1][0] == str(src_dir / "configure")
    assert "--enable-static" in calls[1]
    assert "--disable-shared" in calls[1]
    assert calls[2][:2] == ["make", f"-j{gitdeps.os.cpu_count() or 1}"]
    assert calls[3] == ["make", "install"]
