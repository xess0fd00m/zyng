"""Project location, loading, and ``[tool.zang]`` config access.

A *zang project* is any directory tree whose ``pyproject.toml`` contains a
``[tool.zang]`` table. The :class:`Project` object is the in-memory view of that
configuration plus the resolved filesystem layout.

``[tool.zang]`` schema:
    package        : str          import package name (the ``src/<package>/`` dir).
    modules        : list[str]    Cython module names compiled into the package; each
                                   ``<m>`` maps to ``src/<package>/<m>.pyx`` and the
                                   extension ``<package>.<m>``.
    c-dependencies : list[table]  C/C++ dependencies (see :class:`CDependency`), vendored
                                   into ``include/<name>`` / ``lib/<name>`` by
                                   ``zang add-c``. An empty list means no C deps. Each
                                   entry optionally carries a ``source`` table (see
                                   :class:`CDependencySource`) recording where it came from
                                   -- omitted means a plain local directory (``add-c``'s
                                   original ``--include``/``--lib`` behavior).
    vendor-zig     : bool         Whether this project pins its own ``ziglang`` dev
                                   dependency (``zang new --vendor-zig``) instead of
                                   using the ``ziglang`` env shared across all zang
                                   projects. Defaults to False (shared).

Reads/writes inside the tool use ``tomlkit`` so that round-trip edits preserve the
user's formatting and comments. (Generated ``setup.py`` instead uses stdlib
``tomllib`` for read-only access, since it never needs to write the file.)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Mapping, Optional

import tomlkit

PYPROJECT_NAME = "pyproject.toml"


_SOURCE_KINDS = ("conan", "git")


@dataclass
class CDependencySource:
    """Where a :class:`CDependency` came from, and how to re-fetch it.

    Absent on a :class:`CDependency` entirely means "local": a plain directory
    vendored by ``zang add-c --include``/``--lib`` with nothing to re-fetch.
    When present, ``kind`` discriminates which of the other fields apply:

    Attributes:
        kind: ``"conan"`` or ``"git"``.
        ref: Conan package reference, e.g. ``"fmt/10.2.1"`` (``kind == "conan"``).
        options: Conan package options, e.g. ``["shared=False"]`` (``kind == "conan"``).
        url: Git remote URL (``kind == "git"``).
        rev: Git ref/tag/commit to check out (``kind == "git"``).
        build: Git build recipe, e.g. ``"cmake"`` or ``"plain"`` (``kind == "git"``).
    """

    kind: str
    ref: Optional[str] = None
    options: List[str] = field(default_factory=list)
    url: Optional[str] = None
    rev: Optional[str] = None
    build: Optional[str] = None

    def __post_init__(self) -> None:
        if self.kind not in _SOURCE_KINDS:
            raise ValueError(
                f"unknown c-dependency source kind {self.kind!r}; expected one of "
                f"{_SOURCE_KINDS} (a local directory dependency omits `source` entirely)"
            )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "CDependencySource":
        """Build a :class:`CDependencySource` from a parsed TOML table."""
        return cls(
            kind=str(data["kind"]),
            ref=str(data["ref"]) if data.get("ref") else None,
            options=[str(opt) for opt in data.get("options", [])],
            url=str(data["url"]) if data.get("url") else None,
            rev=str(data["rev"]) if data.get("rev") else None,
            build=str(data["build"]) if data.get("build") else None,
        )

    def to_dict(self) -> "dict[str, Any]":
        """Serialize back to a plain dict, omitting empty optional fields."""
        data: "dict[str, Any]" = {"kind": self.kind}
        if self.ref:
            data["ref"] = self.ref
        if self.options:
            data["options"] = list(self.options)
        if self.url:
            data["url"] = self.url
        if self.rev:
            data["rev"] = self.rev
        if self.build:
            data["build"] = self.build
        return data


@dataclass
class CDependency:
    """A C/C++ dependency registered via ``zang add-c``.

    Attributes:
        name: Dependency name; also the subdirectory name under ``include/``/``lib/``.
        include: Project-root-relative path to the copied headers, or None if this
            dependency contributes no include directory (unusual, but not enforced).
        lib: Project-root-relative path to the copied library directory, or None for
            a header-only dependency.
        libraries: Linker library names (``-l<name>``) to pass to the extension.
        source: Where this dependency was fetched from, or None for a plain local
            directory (``add-c``'s original ``--include``/``--lib`` behavior).
    """

    name: str
    include: Optional[str] = None
    lib: Optional[str] = None
    libraries: List[str] = field(default_factory=list)
    source: Optional[CDependencySource] = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "CDependency":
        """Build a :class:`CDependency` from a parsed TOML table."""
        source = data.get("source")
        return cls(
            name=str(data["name"]),
            include=str(data["include"]) if data.get("include") else None,
            lib=str(data["lib"]) if data.get("lib") else None,
            libraries=[str(lib) for lib in data.get("libraries", [])],
            source=CDependencySource.from_mapping(source) if source else None,
        )

    def to_dict(self) -> "dict[str, Any]":
        """Serialize back to a plain dict, omitting empty optional fields."""
        data: "dict[str, Any]" = {"name": self.name}
        if self.include:
            data["include"] = self.include
        if self.lib:
            data["lib"] = self.lib
        if self.libraries:
            data["libraries"] = list(self.libraries)
        if self.source is not None:
            data["source"] = self.source.to_dict()
        return data


@dataclass
class Project:
    """Resolved view of a zang project.

    Attributes:
        root: Project root (directory containing ``pyproject.toml``).
        package: Import package name (``src/<package>/``).
        modules: Cython module names (each compiled to ``<package>.<module>``).
        c_dependencies: Local C/C++ dependencies from ``[tool.zang]``
            ``c-dependencies``. Empty list means no C/C++ deps.
        vendor_zig: Whether this project pins its own ``ziglang`` dev
            dependency rather than using the env shared across projects.
    """

    root: Path
    package: str
    modules: List[str] = field(default_factory=list)
    c_dependencies: List[CDependency] = field(default_factory=list)
    vendor_zig: bool = False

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
        c_dependencies = [
            CDependency.from_mapping(dep) for dep in table.get("c-dependencies", [])
        ]
        vendor_zig = bool(table.get("vendor-zig", False))
        return cls(
            root=root,
            package=package,
            modules=modules,
            c_dependencies=c_dependencies,
            vendor_zig=vendor_zig,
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
    def include_dir(self) -> Path:
        """Absolute path to the project's ``include/`` directory."""
        return self.root / "include"

    @property
    def lib_dir(self) -> Path:
        """Absolute path to the project's ``lib/`` directory."""
        return self.root / "lib"

    def module_sources(self) -> List[Path]:
        """Return the ``.pyx`` source paths for all configured modules."""
        return [self.src_dir / f"{m}.pyx" for m in self.modules]

    def find_c_dependency(self, name: str) -> Optional[CDependency]:
        """Return the registered :class:`CDependency` named ``name``, if any."""
        for dep in self.c_dependencies:
            if dep.name == name:
                return dep
        return None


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
        raise FileNotFoundError(f"{pyproject} has no [tool.zang] table.") from exc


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


def update_c_dependencies(pyproject: Path, deps: List[CDependency]) -> None:
    """Overwrite ``[tool.zang.c-dependencies]`` as a TOML array of tables.

    Args:
        pyproject: Path to a ``pyproject.toml`` to edit in place.
        deps: The full replacement list of C dependencies.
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

    aot = tomlkit.aot()
    for dep in deps:
        table = tomlkit.table()
        for key, value in dep.to_dict().items():
            table[key] = value
        aot.append(table)
    zang["c-dependencies"] = aot
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")
