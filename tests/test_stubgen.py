"""Unit tests for zyng.stubgen. Real headers are covered by tests/integration."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from zyng import stubgen


def _touch(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")


@pytest.mark.parametrize(
    "name, headers, expected",
    [
        ("zlib", ["zconf.h", "zlib.h"], "zlib.h"),
        ("cjson", ["cjson/cJSON.h"], "cjson/cJSON.h"),
        ("libpng", ["png.h", "pngconf.h"], "png.h"),
        ("fmt", ["fmt/args.h", "fmt/core.h"], "fmt/core.h"),
        ("yaml-cpp", ["yaml-cpp/node.h", "yaml-cpp/yaml.h"], "yaml-cpp/yaml.h"),
        ("other", ["only.hpp"], "only.hpp"),
    ],
)
def test_default_header(tmp_path, name, headers, expected) -> None:
    _touch(tmp_path, *headers)
    assert stubgen.default_header(tmp_path, name) == tmp_path / expected


def test_default_header_asks_when_unclear(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="no headers"):
        stubgen.default_header(tmp_path, "x")
    _touch(tmp_path, "a.h", "b.h")
    with pytest.raises(RuntimeError, match="--header: a.h, b.h"):
        stubgen.default_header(tmp_path, "x")


def test_module_name() -> None:
    assert stubgen.module_name("yaml-cpp") == "yaml_cpp"
    assert stubgen.module_name("7zip") == "_7zip"
    assert stubgen.module_name("import") == "_import"


@pytest.mark.parametrize("block", [1 << 22, 64, 7])
def test_only_nodes_from_the_library_are_read(tmp_path, block) -> None:
    ours, system = str(tmp_path / "a.h"), "/usr/include/stdio.h"

    def node(name, file=None, included=None, inner=None):
        loc = {"offset": 1, **({"file": file} if file else {}), "line": 1}
        if included:
            loc["includedFrom"] = {"file": included}
        return {"id": "0x1", "loc": loc, "name": name, "inner": inner or [{"kind": "X"}]}

    tree = {
        "id": "0x0",
        "inner": [
            {"id": "0x9", "loc": {}, "name": "builtin"},
            node("printf", system, included=ours),
            node("one", ours),
            node("two"),  # no file: the same as before
            # The last file named *inside* a skipped node counts as well.
            node("mixed", system, inner=[{"loc": {"file": ours}}, {"kind": "Y"}] * 40),
            node("three"),
            node("puts", system),
        ],
    }
    dump = io.BytesIO(json.dumps(tree, indent=2).encode())
    dump_read = dump.read
    dump.read = lambda size: dump_read(block)  # type: ignore[method-assign]
    names = [n["name"] for n in stubgen._top_level_nodes(dump, tmp_path)]
    assert names == ["one", "two", "three"]


@pytest.mark.parametrize(
    "value, expected",
    [
        ("0", "int"), ("(-1)", "int"), ("0x7fffffff", "int"), ("0xffffffff", "long long"),
        ("010", "int"), ("1UL", "long long"), ("18446744073709551615ULL", "unsigned long long"),
        ("(1 << KNOWN)", "int"), ("1.5e3", "double"), ("2.0f", "double"),
        ('"1.3"', "const char*"), ("TEXT", "const char*"),
        ("", None), ("UNKNOWN", None), ("sizeof(int)", None), ("(x) + 1", None), ("()", None),
    ],
)  # fmt: skip
def test_macro_types(value, expected) -> None:
    assert stubgen._macro_type(value, {"KNOWN": "int", "TEXT": "const char*"}) == expected


@pytest.mark.parametrize(
    "qual_type, name, expected",
    [
        ("int", "x", "int x"),
        ("const char *", "", "const char*"),
        ("const char *const *", "", "const char* const *"),
        ("char *const", "", "char*"),
        ("const int", "", "int"),
        ("struct item *restrict", "", "item*"),
        ("int[4][2]", "grid", "int grid[4][2]"),
        ("const char *[]", "", "const char**"),
        ("void (*)(void *, int)", "cb", "void (*cb)(void*, int)"),
        ("uint32_t *", "p", "uint32_t* p"),
        ("unsigned", "", "unsigned int"),
        ("const std::vector<std::string> &", "", "const vector[string]&"),
        ("std::map<std::string, item>", "", "map[string, item]"),
        ("lib::item", "", "item"),
    ],
)
def test_types(qual_type, name, expected) -> None:
    writer = stubgen._Writer(cpp=True)
    writer.types.add("item")
    assert writer.declare(qual_type, name) == expected


def test_system_types_are_declared_as_numbers_of_unknown_size() -> None:
    writer = stubgen._Writer(cpp=False)
    assert writer.declare("const off_t *", "", "const long *") == "const off_t*"
    assert writer.declarations[0].lines == ["ctypedef long off_t"]


@pytest.mark.parametrize(
    "qual_type", ["va_list", "foo<int>", "struct (unnamed at a.h:1:1)", "int (*(int))(int)"]
)
def test_unsupported_types(qual_type) -> None:
    with pytest.raises(stubgen._Unsupported):
        stubgen._Writer(cpp=True).declare(qual_type, "x")


def _function(name: str, qual_type: str, *params: dict) -> dict:
    arguments = [{"kind": "ParmVarDecl", **p} for p in params]
    return {"kind": "FunctionDecl", "name": name, "type": {"qualType": qual_type},
            "inner": arguments}  # fmt: skip


def test_cpp_functions() -> None:
    writer = stubgen._Writer(cpp=True)
    number = {"type": {"qualType": "int"}}
    pack = _function("format", "auto (format_string<T...>, T &&...) -> std::string")
    parameters = [
        {"kind": "TemplateTypeParmDecl", "name": "T", "isParameterPack": True},
        pack,
    ]
    writer.visit({
        "kind": "NamespaceDecl", "name": "a", "inner": [
            {"kind": "NamespaceDecl", "name": "v10", "isInline": True, "inner": [
                {"kind": "FunctionTemplateDecl", "name": "format", "inner": parameters},
            ]},
            {"kind": "NamespaceDecl", "name": "re_internal", "inner": [_function("no", "int ()")]},
            _function("f", "int (int, int) noexcept", number, {**number, "init": "c"}),
            _function("bad", "void (va_list)", {"type": {"qualType": "va_list"}}),
        ],
    })  # fmt: skip
    text, _ = writer.render("a.h", "a")
    assert text.startswith("# distutils: language = c++\n")
    assert 'cdef extern from "a.h" namespace "a" nogil:' in text
    assert "    string format(const char*, ...) except +\n" in text
    assert "    int f(int)\n    int f(int, int)\n" in text
    assert "no(" not in text
    assert "#   bad (type va_list)" in text


def test_c_reserved_words_are_renamed() -> None:
    writer = stubgen._Writer(cpp=False)
    writer.visit({
        "kind": "RecordDecl", "name": "s", "tagUsed": "struct", "completeDefinition": True,
        "inner": [{"kind": "FieldDecl", "name": "from", "type": {"qualType": "int"}}],
    })  # fmt: skip
    assert writer.declarations[0].lines == ["cdef struct s:", '    int from_ "from"']


def test_declarations_cython_rejects_are_dropped(tmp_path) -> None:
    writer = stubgen._Writer(cpp=False)
    writer._add("", "good", ["int good(int)"])
    writer._add("", "bad", ["nonsense bad(int)"])
    writer._add("", "s", ["cdef struct s:", "    int a", "    nonsense b"])
    pxd = tmp_path / "lib.pxd"
    stubgen._check(writer, "lib.h", "lib", pxd, tmp_path)
    text = pxd.read_text()
    assert "int good(int)" in text and "    int a\n" in text
    assert "#   bad (rejected by Cython)" in text and "    nonsense" not in text


@pytest.mark.parametrize(
    "line, real",
    [
        ("stub.cpp:1:1: error: FileNotFound", False),  # zig 0.13 to 0.16
        ("stub.c:1:1: error: failed to rename 'tmp/a.o' into '/c/a.o': FileNotFound", False),
        ("stub.c:1:10: fatal error: 'nope.h' file not found", True),
        ("a.h:3:1: error: unknown type name 'class'", True),
        ("In file included from src/error_category.cpp:15:", False),
    ],
)
def test_only_real_compiler_errors_count(line, real) -> None:
    assert stubgen._errors(f"zig: warning: unused\n{line}\n") == ([line] if real else [])


@pytest.fixture
def fake_clang(monkeypatch):
    """Replace zig: return what each language finds, as (nodes, errors)."""
    found = {}
    monkeypatch.setattr(
        stubgen, "_read_ast", lambda argv, *_: found["cpp" if "c++" in argv else "c"]
    )
    monkeypatch.setattr(stubgen, "_read_constants", lambda *_: {"LIMIT": "int"})
    return found


def test_generate_falls_back_to_cpp_and_writes_a_relative_path(tmp_path, fake_clang) -> None:
    _touch(tmp_path, "lib/lib.h")
    fake_clang["c"] = ([], ["lib.h:1:1: error: unknown type name 'namespace'"])
    fake_clang["cpp"] = ([_function("go", "int ()")], [])
    stub = stubgen.generate(["zig"], tmp_path, "lib")
    assert (stub.module, stub.header, stub.example) == ("lib", "lib/lib.h", "go")
    assert stub.names == ["go", "LIMIT"]
    text = stub.path.read_text()
    assert 'from "lib/lib.h"' in text and str(tmp_path) not in text


def test_generate_never_reports_an_empty_file(tmp_path, fake_clang) -> None:
    _touch(tmp_path, "lib.h")
    fake_clang["c"] = fake_clang["cpp"] = ([], [])
    with pytest.raises(RuntimeError, match="nothing usable"):
        stubgen.generate(["zig"], tmp_path, "lib")
    fake_clang["c"] = fake_clang["cpp"] = ([], ["x: error: boom"])
    with pytest.raises(RuntimeError, match="boom"):
        stubgen.generate(["zig"], tmp_path, "lib")
    assert not (tmp_path / "lib.pxd").exists()
