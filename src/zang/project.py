"""Project location, loading, and ``[tool.zang]`` config access.

A *zang project* is any directory tree whose ``pyproject.toml`` contains a
``[tool.zang]`` table. The :class:`Project` object is the in-memory view of that
configuration plus the resolved filesystem layout.

``[tool.zang]`` schema (see also ARCHITECTURE.md):
    package : str          import package name (the ``src/<package>/`` dir).
    modules : list[str]    Cython module names compiled into the package; each
                           ``<m>`` maps to ``src/<package>/<m>.pyx`` and the
                           extension ``<package>.<m>``.
    with_c  : bool         whether Conan-managed C/C++ deps are enabled.

Reads inside the tool use ``tomlkit`` so that round-trip edits preserve the
user's formatting and comments. (Generated ``setup.py`` instead uses stdlib
``tomllib`` for read-only access.)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Mapping, Optional

import tomlkit

PYPROJECT_NAME = "pyproject.toml"
ZANG_DIRNAME = ".zang"


@dataclass
class Project:
    """Resolved view of a zang project.

    Attributes:
        root: Project root (directory containing ``pyproject.toml``).
        package: Import package name (``src/<package>/``).
        modules: Cython module names (each compiled to ``<package>.<module>``).
        with_c: Whether Conan C/C++ dependencies are enabled.
        c_dependencies: Conan package references (``name/version``) declared
            under ``[tool.zang]`` in ``pyproject.toml``.
    """

    root: Path
    package: str
    modules: List[str] = field(default_factory=list)
    with_c: bool = False
    c_dependencies: List[str] = field(default_factory=list)

    @classmethod
    def find(cls, start: Optional[Path] = None) -> "Project":
        """Locate and load the nearest project by walking up from ``start``.

        Args:
            start: Directory to begin the upward search; defaults to cwd.

        Returns:
            The loaded :class:`Project`.

        Raises:
            FileNotFoundError: If no ``[tool.zang]`` project is found.
        """
        return cls.load(find_root(start))

    @classmethod
    def load(cls, root: Path) -> "Project":
        """Load a project given its root directory.

        Args:
            root: Directory containing ``pyproject.toml`` with ``[tool.zang]``.

        Returns:
            The loaded :class:`Project`.
        """
        root = Path(root).resolve()
        table = read_zang_table(root / PYPROJECT_NAME)
        package = str(table["package"])
        modules = [str(m) for m in table.get("modules", ["_core"])]
        with_c = bool(table.get("with_c", False))
        c_dependencies = [str(d) for d in table.get("c-dependencies", [])]
        return cls(
            root=root,
            package=package,
            modules=modules,
            with_c=with_c,
            c_dependencies=c_dependencies,
        )

    @property
    def pyproject_path(self) -> Path:
        """Absolute path to the project's ``pyproject.toml``."""
        return self.root / PYPROJECT_NAME

    @property
    def src_dir(self) -> Path:
        """Absolute path to the package source directory (``src/<package>``)."""
        return self.root / "src" / self.package

    @property
    def zang_dir(self) -> Path:
        """Absolute path to the per-project work directory (``.zang/``)."""
        return self.root / ZANG_DIRNAME

    def module_sources(self) -> List[Path]:
        """Return the ``.pyx`` source paths for all configured modules."""
        return [self.src_dir / f"{m}.pyx" for m in self.modules]


def _has_zang_table(pyproject: Path) -> bool:
    """Return True if ``pyproject`` exists and contains a ``[tool.zang]`` table."""
    if not pyproject.is_file():
        return False
    try:
        doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    except Exception:
        return False
    tool = doc.get("tool")
    return isinstance(tool, Mapping) and "zang" in tool


def find_root(start: Optional[Path] = None) -> Path:
    """Walk up from ``start`` to the nearest ``[tool.zang]`` project root.

    Args:
        start: Directory to begin the search; defaults to the current directory.

    Returns:
        The project root directory.

    Raises:
        FileNotFoundError: If no project root is found above ``start``.
    """
    current = Path(start) if start is not None else Path.cwd()
    current = current.resolve()
    for directory in [current, *current.parents]:
        if _has_zang_table(directory / PYPROJECT_NAME):
            return directory
    raise FileNotFoundError(
        "Not inside a zang project: no pyproject.toml with a [tool.zang] table "
        f"was found in {current} or any parent directory."
    )


def read_zang_table(pyproject: Path) -> Mapping[str, Any]:
    """Read the ``[tool.zang]`` table from ``pyproject`` using tomlkit.

    Args:
        pyproject: Path to a ``pyproject.toml``.

    Returns:
        The ``[tool.zang]`` table as a mapping.
    """
    doc = tomlkit.parse(Path(pyproject).read_text(encoding="utf-8"))
    try:
        return doc["tool"]["zang"]
    except (KeyError, TypeError) as exc:
        raise FileNotFoundError(
            f"{pyproject} has no [tool.zang] table."
        ) from exc


def update_c_dependencies(pyproject: Path, deps: List[str]) -> None:
    """Overwrite the ``c-dependencies`` list in ``[tool.zang]`` in place.

    Args:
        pyproject: Path to ``pyproject.toml``.
        deps: New list of Conan references to persist.
    """
    pyproject = Path(pyproject)
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    tool = doc.get("tool")
    if tool is None:
        tool = tomlkit.table(is_super_table=True)
        doc["tool"] = tool
    zang = tool.get("zang")
    if zang is None:
        zang = tomlkit.table()
        tool["zang"] = zang
    arr = tomlkit.array()
    arr.extend(deps)
    zang["c-dependencies"] = arr
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")


def write_zang_table(pyproject: Path, data: Mapping[str, Any]) -> None:
    """Merge ``data`` into the ``[tool.zang]`` table, preserving formatting.

    Args:
        pyproject: Path to a ``pyproject.toml`` to edit in place.
        data: Keys/values to set under ``[tool.zang]``.
    """
    pyproject = Path(pyproject)
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    tool = doc.get("tool")
    if tool is None:
        tool = tomlkit.table(is_super_table=True)
        doc["tool"] = tool
    zang = tool.get("zang")
    if zang is None:
        zang = tomlkit.table()
        tool["zang"] = zang
    for key, value in data.items():
        zang[key] = value
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")
