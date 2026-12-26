"""Unit tests for zyng.project (find_root, tomlkit round-trip, C-dep schema)."""

from __future__ import annotations

from pathlib import Path

import pytest

from zyng import scaffold
from zyng.project import (
    CDependency,
    CDependencySource,
    Project,
    find_root,
    read_zyng_table,
    update_c_dependencies,
    write_zyng_table,
)


def _make_project(tmp_path: Path, name: str = "demo") -> Path:
    scaffold.render_project(tmp_path, name=name, python="3.10")
    return tmp_path


def test_find_root_at_project_root(tmp_path: Path) -> None:
    _make_project(tmp_path)
    assert find_root(tmp_path) == tmp_path.resolve()


def test_find_root_walks_up_from_subdirectory(tmp_path: Path) -> None:
    _make_project(tmp_path)
    nested = tmp_path / "src" / "demo"
    assert find_root(nested) == tmp_path.resolve()


def test_find_root_raises_outside_project(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        find_root(tmp_path)


def test_project_load_parses_empty_c_dependencies(tmp_path: Path) -> None:
    _make_project(tmp_path)
    project = Project.load(tmp_path)
    assert project.package == "demo"
    assert project.modules == ["_core"]
    assert project.c_dependencies == []


def test_write_zyng_table_preserves_other_keys(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    write_zyng_table(pyproject, {"modules": ["_core", "_extra"]})
    table = read_zyng_table(pyproject)
    assert table["modules"] == ["_core", "_extra"]
    assert table["package"] == "demo"


def test_update_c_dependencies_round_trip(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    deps = [
        CDependency(name="zlib", include="include/zlib", lib="lib/zlib", libraries=["z"]),
        CDependency(name="headeronly", include="include/headeronly"),
    ]
    update_c_dependencies(pyproject, deps)

    project = Project.load(tmp_path)
    assert len(project.c_dependencies) == 2
    zlib = project.find_c_dependency("zlib")
    assert zlib is not None
    assert zlib.include == "include/zlib"
    assert zlib.lib == "lib/zlib"
    assert zlib.libraries == ["z"]

    header_only = project.find_c_dependency("headeronly")
    assert header_only is not None
    assert header_only.lib is None
    assert header_only.libraries == []

    # unrelated formatting/config is untouched
    assert project.package == "demo"


def test_update_c_dependencies_emits_array_of_tables(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    update_c_dependencies(pyproject, [CDependency(name="zlib", include="include/zlib")])
    text = pyproject.read_text()
    assert "[[tool.zyng.c-dependencies]]" in text


def test_update_c_dependencies_can_remove_entries(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    update_c_dependencies(pyproject, [CDependency(name="zlib", include="include/zlib")])
    update_c_dependencies(pyproject, [])
    project = Project.load(tmp_path)
    assert project.c_dependencies == []


def test_cdependency_to_dict_omits_empty_optionals() -> None:
    dep = CDependency(name="foo", include="include/foo")
    assert dep.to_dict() == {"name": "foo", "include": "include/foo"}


def test_cdependency_source_defaults_to_none() -> None:
    dep = CDependency(name="zlib", include="include/zlib")
    assert dep.source is None
    assert "source" not in dep.to_dict()


def test_cdependency_source_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError):
        CDependencySource(kind="bogus")


def test_cdependency_source_conan_round_trip(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    dep = CDependency(
        name="fmt",
        include="include/fmt",
        lib="lib/fmt",
        libraries=["fmt"],
        source=CDependencySource(kind="conan", ref="fmt/10.2.1", options=["shared=False"]),
    )
    update_c_dependencies(pyproject, [dep])

    project = Project.load(tmp_path)
    fmt = project.find_c_dependency("fmt")
    assert fmt is not None
    assert fmt.source == CDependencySource(
        kind="conan", ref="fmt/10.2.1", options=["shared=False"]
    )


def test_cdependency_source_git_round_trip(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    dep = CDependency(
        name="sqlite3",
        include="include/sqlite3",
        lib="lib/sqlite3",
        libraries=["sqlite3"],
        source=CDependencySource(
            kind="git",
            url="https://github.com/sqlite/sqlite",
            rev="version-3.45.1",
            build="configure",
        ),
    )
    update_c_dependencies(pyproject, [dep])

    project = Project.load(tmp_path)
    sqlite3 = project.find_c_dependency("sqlite3")
    assert sqlite3 is not None
    assert sqlite3.source == CDependencySource(
        kind="git",
        url="https://github.com/sqlite/sqlite",
        rev="version-3.45.1",
        build="configure",
    )


def test_local_dependency_has_no_source_after_round_trip(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    update_c_dependencies(pyproject, [CDependency(name="zlib", include="include/zlib")])

    project = Project.load(tmp_path)
    zlib = project.find_c_dependency("zlib")
    assert zlib is not None
    assert zlib.source is None


def test_project_load_discovers_modules_in_subpackages(tmp_path: Path) -> None:
    _make_project(tmp_path)
    (tmp_path / "src/demo/sub").mkdir()
    (tmp_path / "src/demo/sub/_extra.pyx").write_text("")
    project = Project.load(tmp_path)
    assert project.modules == ["_core", "sub._extra"]
    assert all(path.is_file() for path in project.module_sources())


def test_zig_target_pins_glibc_and_leaves_other_targets_alone(monkeypatch) -> None:
    project = Project(root=Path("/p"), package="p", glibc="2.17")
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr("sysconfig.get_config_var", lambda name: ".cpython-312-x86_64-linux-gnu.so")
    assert project.zig_target() == "x86_64-linux-gnu.2.17"
    assert project.zig_target("aarch64-linux-gnu") == "aarch64-linux-gnu.2.17"
    assert project.zig_target("x86_64-windows-gnu") == "x86_64-windows-gnu"
    monkeypatch.setattr("sys.platform", "win32")
    assert project.zig_target() is None
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    monkeypatch.delenv("MACOSX_DEPLOYMENT_TARGET", raising=False)
    assert project.zig_target() == "aarch64-macos.11.0"
