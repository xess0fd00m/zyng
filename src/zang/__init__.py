"""zang -- scaffold and manage Cython projects compiled with zig, managed by uv.

This package is the implementation of the ``zang`` command-line tool. It is a
pure-Python application (no compiled parts) that generates and operates on
*Cython projects*. The generated projects compile Cython sources using the
``ziglang`` PyPI module as a drop-in C/C++ compiler and are managed by ``uv``.

Public surface:
    * :data:`zang.cli.app` -- the Typer application (entry point ``zang``).

Everything else in this package is internal API consumed by ``cli`` and is
subject to change between minor versions.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__: str = "0.1.0"
