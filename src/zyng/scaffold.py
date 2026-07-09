"""Render the project templates from ``zyng/templates/`` onto disk.

This module owns the mapping from Jinja2 templates to generated files and the
name normalisation rules (project name -> import package slug).

Template -> output mapping (relative to project root):
    pyproject.toml.j2    -> pyproject.toml
    _zyng_build.py.j2    -> _zyng_build.py      (PEP 517 zig compiler shim)
    setup.py.j2          -> setup.py
    setup.cfg.j2         -> setup.cfg           (forces the unix compiler class everywhere)
    MANIFEST.in.j2       -> MANIFEST.in
    package_init.py.j2   -> src/<package>/__init__.py
    module.pyx.j2        -> src/<package>/_core.pyx
    module.pyi.j2        -> src/<package>/_core.pyi   (hand-authored stub)
    gitignore.j2         -> .gitignore
    README.md.j2         -> README.md
    test_core.py.j2      -> tests/test_core.py

Plus a few zero-byte marker files written directly (no template needed):
    include/.gitkeep, lib/.gitkeep  -> where `zyng add-c` copies C dependencies
    src/<package>/py.typed          -> PEP 561 typed-package marker
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

import jinja2

TEMPLATES_PACKAGE = "zyng.templates"

#: The default Cython module every scaffolded project starts with.
DEFAULT_MODULE = "_core"


def render_project(dest: Path, name: str, python: str, vendor_zig: bool = False) -> None:
    """Render the full project skeleton into ``dest``.

    Args:
        dest: Target project root directory (created if missing).
        name: Human-facing project/distribution name.
        python: Minimum Python version string, e.g. ``"3.10"``.
        vendor_zig: Pin a per-project ``ziglang`` dev dependency instead of
            using the ``ziglang`` env shared across all zyng projects.
    """
    dest = Path(dest)
    package = package_slug(name)
    modules = [DEFAULT_MODULE]
    context: dict[str, Any] = {
        "name": name,
        "package": package,
        "python": python,
        "modules": modules,
        "vendor_zig": vendor_zig,
    }

    src_dir = dest / "src" / package
    src_dir.mkdir(parents=True, exist_ok=True)

    # template name -> output path relative to dest
    outputs: dict[str, Path] = {
        "pyproject.toml.j2": dest / "pyproject.toml",
        "_zyng_build.py.j2": dest / "_zyng_build.py",
        "setup.py.j2": dest / "setup.py",
        "setup.cfg.j2": dest / "setup.cfg",
        "MANIFEST.in.j2": dest / "MANIFEST.in",
        "gitignore.j2": dest / ".gitignore",
        "README.md.j2": dest / "README.md",
        "package_init.py.j2": src_dir / "__init__.py",
        "module.pyx.j2": src_dir / f"{DEFAULT_MODULE}.pyx",
        "module.pyi.j2": src_dir / f"{DEFAULT_MODULE}.pyi",
        "test_core.py.j2": dest / "tests" / "test_core.py",
    }

    for template_name, out_path in outputs.items():
        out_path.parent.mkdir(parents=True, exist_ok=True)
        rendered = _render(template_name, context)
        if not rendered.endswith("\n"):
            rendered += "\n"
        out_path.write_text(rendered, encoding="utf-8")

    # Zero-byte marker files -- no Jinja content needed.
    for marker in (dest / "include" / ".gitkeep", dest / "lib" / ".gitkeep", src_dir / "py.typed"):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()


def package_slug(name: str) -> str:
    """Normalise a project name into a valid import package identifier.

    Lower-cases, replaces runs of non-alphanumeric characters with ``_``, and
    ensures the result does not start with a digit.

    Args:
        name: The project/distribution name.

    Returns:
        A valid Python package identifier.
    """
    slug = re.sub(r"[^0-9a-zA-Z]+", "_", name.strip().lower())
    slug = slug.strip("_")
    if not slug:
        slug = "pkg"
    if slug[0].isdigit():
        slug = f"_{slug}"
    return slug


def _environment() -> jinja2.Environment:
    """Build the Jinja2 environment bound to the packaged templates."""
    return jinja2.Environment(
        loader=jinja2.PackageLoader("zyng", "templates"),
        autoescape=False,
        keep_trailing_newline=True,
        trim_blocks=False,
        lstrip_blocks=False,
    )


def _render(template_name: str, context: Mapping[str, Any]) -> str:
    """Render a single named template to a string with ``context``."""
    env = _environment()
    template = env.get_template(template_name)
    return template.render(**context)
