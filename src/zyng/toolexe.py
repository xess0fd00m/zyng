"""Resolve a hard dependency's console script without relying on PATH.

``conan``/``autopxd2`` are hard ``[project.dependencies]`` of zyng itself
(see ``conan.py``/``stubgen.py``), installed into the *same* venv as zyng --
but that venv's own ``bin``/``Scripts`` directory isn't necessarily on the
user's PATH. Notably, ``uv tool install zyng`` creates an isolated venv for
zyng and only publishes zyng's own entry point to ``~/.local/bin``; a
dependency's console script (e.g. ``conan``) lands as a sibling inside that
isolated venv's ``bin/`` and is invisible to a plain ``subprocess.run(["conan",
...])`` relying on the *caller's* PATH.

Resolving against ``sys.executable``'s own directory instead sidesteps PATH
entirely: every console script for the interpreter currently running zyng --
whether that's a ``uv tool install`` isolate or a project's own ``.venv`` --
lives right there alongside ``python`` itself.
"""

from __future__ import annotations

import sys
from pathlib import Path


def resolve(name: str) -> str:
    """Resolve ``name`` as a sibling console script of the running interpreter.

    Falls back to the bare ``name`` (i.e. a PATH lookup by the caller) if no
    such sibling exists -- e.g. running from an unpackaged source checkout
    where ``name`` was installed some other way.
    """
    sibling = Path(sys.executable).parent / (
        f"{name}.exe" if sys.platform == "win32" else name
    )
    return str(sibling) if sibling.is_file() else name
