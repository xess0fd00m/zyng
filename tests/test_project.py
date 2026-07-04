"""Unit tests for zang.project (find_root, tomlkit round-trip, C-dep schema)."""

from __future__ import annotations

from pathlib import Path

import pytest

from zang import scaffold
from zang.project import (
    CDependency,
    Project,
    find_root,
    read_zang_table,
    update_c_dependencies,
    write_zang_table,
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


def test_write_zang_table_preserves_other_keys(tmp_path: Path) -> None:
    _make_project(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    write_zang_table(pyproject, {"modules": ["_core", "_extra"]})
    table = read_zang_table(pyproject)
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
    assert "[[tool.zang.c-dependencies]]" in text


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
