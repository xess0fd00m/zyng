"""Project location, loading, and ``[tool.zyng]`` config access.

A *zyng project* is any directory tree whose ``pyproject.toml`` contains a
``[tool.zyng]`` table. The :class:`Project` object is the in-memory view of that
configuration plus the resolved filesystem layout.

``[tool.zyng]`` schema:
    package        : str          import package name (the ``src/<package>/`` dir).
    modules        : list[str]    Cython module names compiled into the package; each
                                   ``<m>`` maps to ``src/<package>/<m>.pyx`` and the
                                   extension ``<package>.<m>``.
    c-dependencies : list[table]  C/C++ dependencies (see :class:`CDependency`), vendored
                                   into ``include/<name>`` / ``lib/<name>`` by
                                   ``zyng add-c``. An empty list means no C deps. Each
                                   entry optionally carries a ``source`` table (see
                                   :class:`CDependencySource`) recording where it came from
                                   -- omitted means a plain local directory (``add-c``'s
                                   original ``--include``/``--lib`` behavior).
    vendor-zig     : bool         Whether this project pins its own ``ziglang`` dev
                                   dependency (``zyng init --vendor-zig``) instead of
                                   using the ``ziglang`` env shared across all zyng
                                   projects. Defaults to False (shared).

Reads/writes inside the tool use ``tomlkit`` so that round-trip edits preserve the
user's formatting and comments. (Generated ``setup.py`` instead uses stdlib
``tomllib`` for read-only access, since it never needs to write the file.)
"""

from __future__ import annotations

import os
import platform
import sys
import sysconfig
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
    vendored by ``zyng add-c --include``/``--lib`` with nothing to re-fetch.
    When present, ``kind`` discriminates which of the other fields apply:

    Attributes:
        kind: ``"conan"`` or ``"git"``.
        ref: Conan package reference, e.g. ``"fmt/10.2.1"`` (``kind == "conan"``).
        options: Conan package options, e.g. ``["shared=False"]``, or CMake variables
            (``kind == "git"``).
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
    """A C/C++ dependency registered via ``zyng add-c``.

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
    """Resolved view of a zyng project.

    Attributes:
        root: Project root (directory containing ``pyproject.toml``).
        package: Import package name (``src/<package>/``).
        modules: Cython module names found under ``src/<package>/``, dotted for
            subpackages (each compiled to ``<package>.<module>``).
        c_dependencies: Local C/C++ dependencies from ``[tool.zyng]``
            ``c-dependencies``. Empty list means no C/C++ deps.
        vendor_zig: Whether this project pins its own ``ziglang`` dev
            dependency rather than using the env shared across projects.
        glibc: Oldest glibc that Linux wheels must run on.
    """

    root: Path
    package: str
    modules: List[str] = field(default_factory=list)
    c_dependencies: List[CDependency] = field(default_factory=list)
    vendor_zig: bool = False
    glibc: str = "2.28"

    @classmethod
    def find(cls, start: Optional[Path] = None) -> "Project":
        """Locate and load the nearest project by walking up from ``start``.

        Args:
            start: Directory to begin the upward search; defaults to cwd.

        Returns:
            The loaded :class:`Project`.

        Raises:
            FileNotFoundError: If no ``[tool.zyng]`` project is found.
        """
        return cls.load(find_root(start))

    @classmethod
    def load(cls, root: Path) -> "Project":
        """Load a project given its root directory.

        Args:
            root: Directory containing ``pyproject.toml`` with ``[tool.zyng]``.

        Returns:
            The loaded :class:`Project`.
        """
        root = Path(root).resolve()
        table = read_zyng_table(root / PYPROJECT_NAME)
        package = str(table["package"])
        src_dir = root / "src" / package
        modules = [
            ".".join(path.relative_to(src_dir).with_suffix("").parts)
            for path in sorted(src_dir.rglob("*.pyx"))
        ]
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
            glibc=str(table.get("glibc", "2.28")),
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

    def zig_target(self, target: Optional[str] = None) -> Optional[str]:
        """Return the zig target C/C++ dependencies must be built for.

        Matches what the generated ``setup.py`` compiles the extension for, so
        a dependency can't pull this machine's CPU or glibc into a wheel.

        Args:
            target: A triple the user asked for; only gets the glibc version.
        """
        if target is None:
            if sys.platform == "darwin":
                arch = {"arm64": "aarch64"}.get(platform.machine(), platform.machine())
                return f"{arch}-macos.{os.environ.get('MACOSX_DEPLOYMENT_TARGET', '11.0')}"
            if sys.platform != "linux":
                return None
            libc = "musl" if "musl" in (sysconfig.get_config_var("EXT_SUFFIX") or "") else "gnu"
            target = f"{platform.machine()}-linux-{libc}"
        return f"{target}.{self.glibc}" if target.endswith("-linux-gnu") else target

    def module_sources(self) -> List[Path]:
        """Return the ``.pyx`` source paths for all modules."""
        return [self.src_dir.joinpath(*m.split(".")).with_suffix(".pyx") for m in self.modules]

    def find_c_dependency(self, name: str) -> Optional[CDependency]:
        """Return the registered :class:`CDependency` named ``name``, if any."""
        for dep in self.c_dependencies:
            if dep.name == name:
                return dep
        return None


def _has_zyng_table(pyproject: Path) -> bool:
    """Return True if ``pyproject`` exists and contains a ``[tool.zyng]`` table."""
    if not pyproject.is_file():
        return False
    try:
        doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    except Exception:
        return False
    tool = doc.get("tool")
    return isinstance(tool, Mapping) and "zyng" in tool


def find_root(start: Optional[Path] = None) -> Path:
    """Walk up from ``start`` to the nearest ``[tool.zyng]`` project root.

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
        if _has_zyng_table(directory / PYPROJECT_NAME):
            return directory
    raise FileNotFoundError(
        "Not inside a zyng project: no pyproject.toml with a [tool.zyng] table "
        f"was found in {current} or any parent directory."
    )


def read_zyng_table(pyproject: Path) -> Mapping[str, Any]:
    """Read the ``[tool.zyng]`` table from ``pyproject`` using tomlkit.

    Args:
        pyproject: Path to a ``pyproject.toml``.

    Returns:
        The ``[tool.zyng]`` table as a mapping.
    """
    doc = tomlkit.parse(Path(pyproject).read_text(encoding="utf-8"))
    try:
        return doc["tool"]["zyng"]
    except (KeyError, TypeError) as exc:
        raise FileNotFoundError(f"{pyproject} has no [tool.zyng] table.") from exc


def write_zyng_table(pyproject: Path, data: Mapping[str, Any]) -> None:
    """Merge ``data`` into the ``[tool.zyng]`` table, preserving formatting.

    Args:
        pyproject: Path to a ``pyproject.toml`` to edit in place.
        data: Keys/values to set under ``[tool.zyng]``.
    """
    pyproject = Path(pyproject)
    doc = tomlkit.parse(pyproject.read_text(encoding="utf-8"))
    tool = doc.get("tool")
    if tool is None:
        tool = tomlkit.table(is_super_table=True)
        doc["tool"] = tool
    zyng = tool.get("zyng")
    if zyng is None:
        zyng = tomlkit.table()
        tool["zyng"] = zyng
    for key, value in data.items():
        zyng[key] = value
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")


def update_c_dependencies(pyproject: Path, deps: List[CDependency]) -> None:
    """Overwrite ``[tool.zyng.c-dependencies]`` as a TOML array of tables.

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
    zyng = tool.get("zyng")
    if zyng is None:
        zyng = tomlkit.table()
        tool["zyng"] = zyng

    aot = tomlkit.aot()
    for dep in deps:
        table = tomlkit.table()
        for key, value in dep.to_dict().items():
            table[key] = value
        aot.append(table)
    zyng["c-dependencies"] = aot
    pyproject.write_text(tomlkit.dumps(doc), encoding="utf-8")
