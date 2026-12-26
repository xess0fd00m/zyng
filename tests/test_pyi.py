"""Unit tests for zyng.pyi, with Cython's real parser."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from zyng import pyi, scaffold
from zyng.project import Project


@pytest.fixture
def stub(tmp_path):
    """Return a function that gives the stub of some Cython code, without its header."""

    def render(code: str) -> str:
        source = tmp_path / "m.pyx"
        source.write_text(code, encoding="utf-8")
        text = pyi.render(source)
        assert text.startswith(pyi.MARKER + "m.pyx")
        return text.split("\n", 3)[3]

    return render


@pytest.mark.parametrize(
    "c_type, python",
    [
        ("int", "int"), ("unsigned long long", "int"), ("uint32_t", "int"), ("size_t", "int"),
        ("double", "float"), ("float complex", "complex"), ("bint", "bool"),
        ("const char*", "bytes"), ("char**", "Any"), ("void*", "Any"),
        ("str", "str"), ("list", "list"), ("object", "Any"), ("double[::1]", "Any"),
        ("string", "bytes"), ("vector[string]", "list[bytes]"), ("set[int]", "set[int]"),
        ("vector[vector[double]]", "list[list[float]]"), ("pair[int, double]", "tuple[int, float]"),
        ("cppmap[string, int]", "Any"), ("map[string, int]", "dict[bytes, int]"),
        ("cnp.ndarray[cnp.float64_t, ndim=2]", "numpy.ndarray"), ("cnp.int64_t", "int"),
        ("Mystery", "Any"), ("other.Thing", "Any"), ("Local", "Local"),
    ],
)  # fmt: skip
def test_types(stub, c_type, python) -> None:
    text = stub(f"cimport numpy as cnp\ncdef class Local: pass\ndef f({c_type} x): pass\n")
    assert f"def f(x: {python}) -> None: ..." in text
    assert ("import numpy\n" in text) == ("numpy." in python)


def test_signatures(stub) -> None:
    text = stub(
        "from typing import Optional, Sequence\n"
        "def a(x, /, int y=1, *args, bint flag=False, **kw) -> Optional[int]: pass\n"
        "def b(list l or None, str s=None, *, big=10UL, c=make()): return s\n"
        "def c(): yield 1\n"
        "async def d(): pass\n"
        "def e() -> Unseen: pass\n"
        "cpdef double g(double w, double h=2.5) except -1: return w\n"
        "cdef int hidden(int x): return x\n"
        "def outer():\n    def inner(): return 1\n    use(inner)\n"
    )
    assert (
        "def a(x: Any, /, y: int = 1, *args: Any, flag: bool = False, **kw: Any) -> Optional[int]"
    ) in text
    assert "def b(l: list | None, s: str | None = None, *, big: Any = 10, c: Any = ...) -> Any" in text
    assert "def c() -> Iterator[Any]: ..." in text
    assert "async def d() -> None: ..." in text
    assert "def e() -> Any: ..." in text
    assert "def g(w: float, h: float = 2.5) -> float: ..." in text
    assert "def outer() -> None: ..." in text
    assert "hidden" not in text
    assert "from typing import Optional\n" in text and "Sequence" not in text


def test_classes(stub) -> None:
    text = stub(
        "cdef class Point(Base):\n"
        '    """A point."""\n'
        "    cdef public double x\n"
        "    cdef readonly bytes tag\n"
        "    cdef int secret\n"
        "    def __cinit__(self, double x): pass\n"
        "    def __dealloc__(self): pass\n"
        "    def __len__(self): return 2\n"
        "    cpdef Point add(self, Point other): return other\n"
        "    @property\n    def norm(self) -> float: return 1.0\n"
        "    @norm.setter\n    def norm(self, value): pass\n"
        "    @staticmethod\n    def origin(int n): pass\n"
        "class Error(ValueError): pass\n"
    )
    assert text.strip() == '''from typing import Any

class Point:
    """A point."""
    x: float
    @property
    def tag(self) -> bytes: ...
    def __init__(self, x: float) -> None: ...
    def __len__(self) -> int: ...
    def add(self, other: Point) -> Point: ...
    @property
    def norm(self) -> float: ...
    @norm.setter
    def norm(self, value: Any) -> None: ...
    @staticmethod
    def origin(n: int) -> None: ...

class Error(ValueError):
    ...'''


def test_enums_variables_and_decorators(stub) -> None:
    text = stub(
        "cimport cython\nimport functools\nimport os.path\n"
        "cpdef enum Color:\n    RED = 1\n    BLUE\n"
        "__all__ = ['f']\nLIMIT = 3\nNAMES: list = []\n_private = 1\nother = os.getcwd()\n"
        "@cython.boundscheck(False)\ndef f(): return 1\n"
        "@functools.lru_cache\ndef cached(x): return x\n"
        "if LIMIT:\n    def g(): pass\nelse:\n    def g(int other): pass\n"
    )
    assert "class Color(IntFlag):\n    RED = 1\n    BLUE = ...\nRED: Color\n" in text
    assert "__all__ = ['f']\nLIMIT: int\nNAMES: list\nother: Any\n" in text
    assert "def f() -> Any: ..." in text and "cached: Any" in text
    assert text.count("def g(") == 1 and "_private" not in text and "import os" not in text


def test_docstrings_survive_quotes_and_cpp_syntax_parses(stub) -> None:
    text = stub(
        "def f():\n    '''Say \"hi\"'''\n    cdef Foo* p = new Foo()\n    del p\n"
        'def g():\n    """One.\n\n    Two.\n    """\n'
    )
    namespace: dict = {}
    exec(text, namespace)
    assert namespace["f"].__doc__ == 'Say "hi"'
    assert inspect.getdoc(namespace["g"]) == "One.\n\nTwo."


@pytest.fixture
def project(tmp_path) -> Project:
    scaffold.render_project(tmp_path, name="demo", python="3.10")
    return Project.load(tmp_path)


OLD_STUB = """\
# Hand-authored stub for the compiled extension demo._core.
#
from typing import Any

def hello() -> str: ...
def c_sqrt(x: float) -> float: ...
def primes(n: int) -> list[int]: ...
def mean(values: Any) -> float:
    '''doc'''
"""


def test_refresh_writes_only_what_changed(project) -> None:
    stub = project.root / "src/demo/_core.pyi"
    assert pyi.refresh(project) == ([stub], [], None)
    for name in ("hello", "c_sqrt", "primes", "mean"):
        assert f"def {name}(" in stub.read_text()
    assert pyi.refresh(project) == ([], [], None)


def test_refresh_covers_nested_modules(project) -> None:
    nested: Path = project.root / "src/demo/sub/fast.pyx"
    nested.parent.mkdir()
    nested.write_text("def go(): pass\n")
    assert nested.with_suffix(".pyi") in pyi.refresh(project)[0]


def test_refresh_replaces_the_old_template_but_not_your_work(project) -> None:
    stub = project.root / "src/demo/_core.pyi"
    stub.write_text(OLD_STUB)
    assert pyi.refresh(project)[0] == [stub]

    mine = OLD_STUB + "def extra() -> int: ...\n"
    stub.write_text(mine)
    assert pyi.refresh(project) == ([], [stub], None)
    assert stub.read_text() == mine


def test_refresh_reports_a_syntax_error_and_keeps_the_last_stub(project) -> None:
    pyi.refresh(project)
    stub = project.root / "src/demo/_core.pyi"
    before = stub.read_text()
    (project.root / "src/demo/_core.pyx").write_text("def broken(:\n")
    written, kept, problem = pyi.refresh(project)
    assert (written, kept) == ([], []) and problem.startswith("_core.pyx: ")
    assert stub.read_text() == before
