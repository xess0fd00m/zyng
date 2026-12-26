"""Generate a Cython ``.pxd`` from a vendored C or C++ library's headers.

Backs ``zyng add-c`` and ``zyng gen-stubs``: writes ``include/<name>/<module>.pxd``
so a project's ``.pyx`` files can ``cimport`` the library straight away. That
directory is on Cython's search path already (``include_path`` in ``setup.py``)
and is removed together with the library.

The headers are read by zig's own clang (``-ast-dump=json``), the compiler that
later builds the extension, so nothing else has to be installed and the types
are those the build will see. Macro constants are not part of the AST; they come
from the preprocessor (``-E -dD``).

What Cython cannot express (most templates, unnamed nested types, ``va_list``)
is left out and listed in a comment. Every generated file is checked with Cython
before it is reported as usable: a declaration it rejects is dropped, and a file
without any declaration is an error rather than an empty success.
"""

from __future__ import annotations

import json
import keyword
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Dict, Iterator, List, Optional, Sequence, Set, Tuple

HEADER_SUFFIXES = (".h", ".hpp", ".hh", ".hxx")

# Main headers that cannot be guessed from the library's name.
_MAIN_HEADERS = {
    "bzip2": "bzlib.h",
    "fmt": "fmt/core.h",
    "libjpeg": "jpeglib.h",
    "libtiff": "tiffio.h",
    "openssl": "openssl/ssl.h",
}

_RESERVED = set(keyword.kwlist) | {"cdef", "cpdef", "ctypedef", "cimport", "include"}
_RESERVED |= {"DEF", "IF", "ELIF", "ELSE", "NULL"}

_ARITHMETIC = {
    "char", "signed char", "unsigned char", "short", "unsigned short", "int",
    "unsigned int", "long", "unsigned long", "long long", "unsigned long long",
    "float", "double", "long double",
}  # fmt: skip

# Types to take from Cython's own declarations, by the module that has them.
_CIMPORTS = {
    **{f"{u}int{n}_t": "libc.stdint" for u in ("", "u") for n in (8, 16, 32, 64)},
    **dict.fromkeys(("intptr_t", "uintptr_t", "intmax_t", "uintmax_t"), "libc.stdint"),
    "FILE": "libc.stdio",
    "time_t": "libc.time",
    "wchar_t": "libc.stddef",
    "bool": "libcpp",
}
_STD = {
    "string": "string", "vector": "vector", "map": "map", "set": "set", "pair": "pair",
    "unordered_map": "unordered_map", "unordered_set": "unordered_set", "list": "list",
    "deque": "deque", "optional": "optional", "string_view": "string_view", "shared_ptr": "memory", "unique_ptr": "memory",
}  # fmt: skip
_OPERATORS = set("== != < > <= >= + - * / % [] () ! ++ -- << >> & | ^".split())


class _Unsupported(Exception):
    """A declaration Cython has no equivalent for."""


@dataclass
class Stub:
    """A generated ``.pxd``.

    Attributes:
        path: Where it was written.
        module: Name to ``cimport``.
        header: The header it declares, relative to the include directory.
        names: Functions, types and constants it offers.
        example: One of them, preferably a function.
        skipped: How many declarations Cython cannot express.
    """

    path: Path
    module: str
    header: str
    names: List[str]
    example: str
    skipped: int


def module_name(name: str) -> str:
    """Return ``name`` as something ``cimport`` accepts (``yaml-cpp`` -> ``yaml_cpp``)."""
    module = re.sub(r"\W", "_", name)
    return f"_{module}" if module[0].isdigit() or module in _RESERVED else module


def default_header(include_dir: Path, name: str) -> Path:
    """Pick the header to read when none is given.

    Looks for a file named after the library, with or without a ``lib`` prefix,
    directly in ``include_dir`` and then one folder down; otherwise takes the
    only header there is.

    Raises:
        RuntimeError: If there is no header, or no obvious one.
    """
    known = _MAIN_HEADERS.get(name.lower())
    if known and (include_dir / known).is_file():
        return include_dir / known

    bare = re.sub(r"^lib", "", name.lower())
    levels = [
        sorted(p for p in include_dir.glob(pattern) if p.suffix in HEADER_SUFFIXES)
        for pattern in ("*", "*/*")
    ]
    for stem in (name.lower(), bare, f"lib{bare}", *re.split(r"[-_.]", name.lower())):
        for headers in levels:
            for header in headers:
                if header.stem.lower() == stem:
                    return header
    for headers in levels:
        if len(headers) == 1:
            return headers[0]
        if headers:
            break
    found = levels[0] + levels[1]
    if not found:
        raise RuntimeError(f"no headers found in {include_dir}")
    shown = ", ".join(h.relative_to(include_dir).as_posix() for h in found[:12])
    more = f" and {len(found) - 12} more" if len(found) > 12 else ""
    raise RuntimeError(f"cannot tell which header is the main one; pass --header: {shown}{more}")


# --- reading headers with zig ------------------------------------------------


def _clang(
    zig: Sequence[str], cpp: bool, include_dir: Path, header: str, target: Optional[str], cwd: Path
) -> List[str]:
    """Return the command that reads ``header``, up to what to do with it."""
    source = cwd / ("stub.cpp" if cpp else "stub.c")
    # The usual system headers first: many C headers forget to include them.
    system = "" if cpp else "#include <stddef.h>\n#include <stdint.h>\n#include <stdio.h>\n"
    source.write_text(f'{system}#include "{header}"\n', encoding="utf-8")
    # The flags of setup.py, because headers may declare less with NDEBUG.
    argv = [*zig, "c++" if cpp else "cc", "-O2", "-DNDEBUG", "-I", str(include_dir)]
    return argv + (["-target", target] if target else []) + [str(source)]


def _errors(stderr: str) -> List[str]:
    """Return the compiler's errors, without zig's about having no object file.

    That one is ``error: FileNotFound`` up to zig 0.16 and ``error: failed to
    rename ...: FileNotFound`` since; clang says ``file not found``.
    """
    return [
        line
        for line in stderr.splitlines()
        if "error:" in line and not line.rstrip().endswith("FileNotFound")
    ]


def _last_file(text: bytes) -> Optional[str]:
    """Return the last file name in a piece of the dump, if it names any."""
    end = len(text)
    while True:
        at = text.rfind(b'"file": "', 0, end)
        if at < 0:
            return None
        # "includedFrom" says where a file was included, not where we are.
        if not text[max(0, at - 200) : at].rstrip().endswith(b'"includedFrom": {'):
            line = text[at : text.index(b"\n", at)].rstrip().rstrip(b",")
            return json.loads(b"{" + line + b"}")["file"]
        end = at


def _top_level_nodes(dump: IO[bytes], include_dir: Path) -> Iterator[dict]:
    """Yield the top-level AST nodes that come from ``include_dir``.

    A C++ header brings hundreds of megabytes of standard library along, so the
    dump is read in blocks and only the nodes worth keeping are parsed. clang
    names a file only when it differs from the previous location's, hence the
    running ``current``. Nodes are told apart by the dump's indentation.
    """
    root = include_dir.resolve()
    ours: Dict[str, bool] = {}
    current = ""
    keep: Optional[bool] = None  # not known yet
    buffer = b""
    inside = False

    def is_ours(path: str) -> bool:
        if path not in ours:
            ours[path] = bool(path) and Path(path).resolve().is_relative_to(root)
        return ours[path]

    for block in iter(lambda: dump.read(1 << 22), b""):
        buffer += block.replace(b"\r\n", b"\n")
        while True:
            if not inside:
                start = buffer.find(b"\n    {\n")
                if start < 0:
                    buffer = buffer[-8:]
                    break
                buffer, inside, keep = buffer[start + 1 :], True, None
            end = buffer.find(b"\n    }")
            whole = 0 <= end < len(buffer) - 8  # the next lines are there too
            if keep is None:
                inner = buffer.find(b'\n      "inner": [')
                head = inner if inner >= 0 and (end < 0 or inner < end) else end if whole else -1
                if head < 0:
                    break
                current = _last_file(buffer[: head + 1]) or current
                keep = is_ours(current)
            if not whole:
                if not keep:
                    # Keep a tail: a file name may be cut in two.
                    cut = buffer.rfind(b"\n", 0, max(0, len(buffer) - 4096))
                    if cut > 0:
                        current = _last_file(buffer[: cut + 1]) or current
                        buffer = buffer[cut:]
                break
            node, buffer, inside = buffer[: end + 6], buffer[end + 6 :], False
            current = _last_file(node + b"\n") or current
            if keep:
                yield json.loads(node)


def _read_ast(argv: Sequence[str], include_dir: Path, cwd: Path) -> Tuple[List[dict], List[str]]:
    """Return the header's top-level declarations and the compiler's errors."""
    # -c, or some zig versions go on to build libc++ for linking.
    command = [*argv, "-c", "-o", "stub.o", "-Xclang", "-ast-dump=json"]
    # stderr goes to a file: a second pipe could fill up and block the first.
    with open(cwd / "stderr.txt", "w+", encoding="utf-8", errors="replace") as stderr:
        process = subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=stderr
        )
        assert process.stdout is not None
        with process.stdout:
            nodes = list(_top_level_nodes(process.stdout, include_dir))
        process.wait()
        stderr.seek(0)
        return nodes, _errors(stderr.read())


_NUMBER = re.compile(r"(?:0[xX][0-9a-fA-F]+|\d+)([uUlL]*)")
_FLOAT = re.compile(r"-?(?:\d+\.\d*|\.\d+|\d+(?=[eE]))(?:[eE][-+]?\d+)?[fFlL]?")
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def _macro_type(value: str, known: Dict[str, str]) -> Optional[str]:
    """Return the C type of a macro's value if it is a plain constant."""
    while value.startswith("(") and value.endswith(")") and "(" not in value[1:-1]:
        value = value[1:-1].strip()
    if _STRING.fullmatch(value):
        return "const char*"
    if _FLOAT.fullmatch(value):
        return "double"
    if value in known:
        return known[value]
    tokens = re.findall(r"0[xX][0-9a-fA-F]+\w*|\d+\w*|\w+|<<|>>|\S", value)
    result = "int"
    operands = 0
    for token in tokens:
        number = _NUMBER.fullmatch(token)
        if number:
            operands += 1
            digits = token.rstrip("uUlL")
            octal = len(digits) > 1 and digits.isdigit() and digits[0] == "0"
            size = int(digits, 8 if octal and not set(digits) & set("89") else 0 if not octal else 10)
            if size > 2**63 - 1:
                result = "unsigned long long"
            elif (size > 2**31 - 1 or number.group(1)) and result == "int":
                result = "long long"
        elif known.get(token) in ("int", "long long", "unsigned long long"):
            operands += 1
            result = max(result, known[token], key=("int", "long long", "unsigned long long").index)
        elif token not in ("(", ")", "+", "-", "*", "|", "&", "~", "^", "<<", ">>"):
            return None
    return result if operands else None


def _read_constants(argv: Sequence[str], include_dir: Path, cwd: Path) -> Dict[str, str]:
    """Return the C type of each constant macro defined by the library's headers."""
    result = subprocess.run(
        [*argv, "-E", "-dD"], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace",
    )  # fmt: skip
    root = include_dir.resolve()
    ours = False
    constants: Dict[str, str] = {}
    for line in result.stdout.splitlines():
        marker = re.match(r'# \d+ (".*?")(?: |$)', line)
        if marker:
            ours = Path(json.loads(marker.group(1))).resolve().is_relative_to(root)
            continue
        macro = re.match(r"#(define|undef) (\w+)(?: (.*))?$", line)
        if not macro:
            continue
        constants.pop(macro.group(2), None)
        if ours and macro.group(1) == "define" and not macro.group(2).startswith("_"):
            ctype = _macro_type((macro.group(3) or "").strip(), constants)
            if ctype:
                constants[macro.group(2)] = ctype
    return constants


# --- writing Cython ----------------------------------------------------------


def _split(text: str) -> List[str]:
    """Split on the commas that are not inside brackets."""
    parts, depth, start = [], 0, 0
    for i, char in enumerate(text):
        if char in "<([":
            depth += 1
        elif char in ">)]":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def _function_type(qual_type: str) -> Tuple[str, List[str], bool]:
    """Split ``int (char *, ...) noexcept`` into result, parameters and noexcept."""
    text = re.sub(r"\s*__attribute__\(\(.*?\)\)+", "", qual_type).strip()
    text, _, trailing = text.partition(" -> ")
    text = re.sub(r"\bthrow\(\)", "noexcept", text)
    noexcept = bool(re.search(r"\bnoexcept$", trailing or text))
    trailing = re.sub(r"\s*\bnoexcept$", "", trailing)
    text = text[: text.rfind(")") + 1]
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        depth += {")": 1, "(": -1}.get(text[i], 0)
        if depth == 0:
            break
    else:
        raise _Unsupported("function type")
    result = trailing or text[:i].strip()
    if not text or "(" in result:
        raise _Unsupported("returns a function pointer")
    params = _split(text[i + 1 : -1])
    return result, [] if params == ["void"] else params, noexcept


@dataclass
class _Declaration:
    """Lines of the ``.pxd`` that stand or fall together; the first is the header."""

    namespace: str
    lines: List[str]
    name: str = ""


@dataclass
class _Writer:
    """Turns AST nodes into Cython declarations."""

    cpp: bool
    declarations: List[_Declaration] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    imports: Set[Tuple[str, str]] = field(default_factory=set)
    types: Set[str] = field(default_factory=set)
    _seen: Dict[str, Tuple[str, Set[str]]] = field(default_factory=dict)
    _complete: Set[str] = field(default_factory=set)
    _anonymous: Dict[str, dict] = field(default_factory=dict)

    # types

    def _base(self, name: str, desugared: str, params: Set[str]) -> str:
        """Return the Cython spelling of a type without pointers or qualifiers."""
        tag = re.match(r"(struct|union|enum|class) ", name)
        name = re.sub(r"^(struct|union|enum|class|typename) ", "", name).strip()
        name = {"unsigned": "unsigned int", "_Bool": "bint"}.get(name, name)
        if name in _ARITHMETIC or name in ("void", "bint") or name in params:
            return name
        if "<" in name:
            template, _, rest = name.partition("<")
            template = template.replace("std::", "", 1) if template.startswith("std::") else ""
            if template not in _STD or not rest.endswith(">"):
                raise _Unsupported(f"template type {name}")
            args = [self.declare(arg, "", params=params) for arg in _split(rest[:-1])]
            self.imports.add((f"libcpp.{_STD[template]}", template))
            return f"{template}[{', '.join(args)}]"
        if name in ("std::string", "std::string_view"):
            self.imports.add((f"libcpp.{name[5:]}", name[5:]))
            return name[5:]
        scope, _, short = name.rpartition("::")
        if short in self.types and scope.rpartition("::")[2] not in self.types:
            return short
        if scope in ("", "std"):
            if short in ("size_t", "ssize_t", "ptrdiff_t"):
                return short
            if short in _CIMPORTS:
                self.imports.add((_CIMPORTS[short], short))
                return short
        if not re.fullmatch(r"\w+", name) or "va_list" in name:
            raise _Unsupported(f"type {name}")
        if tag and not self.cpp:  # a system struct, e.g. ``struct sockaddr``
            self._add("", name, [f"cdef {tag.group(1)} {name}:", "    pass"])
            self.types.add(name)
            return name
        if desugared in _ARITHMETIC:  # a system typedef, e.g. ``off_t``
            # C decides the real size; Cython only needs to know it is a number.
            self._add("", name, [f"ctypedef {desugared} {name}"])
            self.types.add(name)
            return name
        raise _Unsupported(f"type {name}")

    def declare(
        self, qual_type: str, name: str, desugared: str = "", params: Optional[Set[str]] = None
    ) -> str:
        """Return ``name`` declared with a C type, e.g. ``const char* name``."""
        params = params or set()
        text = re.sub(r"\b(volatile|restrict|__restrict|_Nonnull|_Nullable)\b", "", qual_type)
        text = re.sub(r"\s*__attribute__\(\(.*?\)\)+", "", text).strip()
        if "(unnamed" in text or "(anonymous" in text:
            raise _Unsupported("unnamed type")

        pointer = re.fullmatch(r"([^()]*)\(\*(?:const)?\)\s*(\(.*\))(?: noexcept)?", text)
        if pointer or (text.endswith(")") and "(" in text):
            if pointer:
                text, name = pointer.group(1) + pointer.group(2), f"(*{name})"
            result, arguments, _ = _function_type(text)
            rendered = ", ".join(self._parameters(arguments, params))
            return f"{self.declare(result, '', params=params)} {name}({rendered})"

        array = re.fullmatch(r"(.*?)\s*((?:\[\w*\])+)", text)
        if array:
            element = re.sub(r"\s*(?:\[\w*\])+$", "", desugared)
            if not name:  # a parameter: really a pointer
                return self.declare(array.group(1) + " *", "", element + " *", params)
            return self.declare(array.group(1), name, element, params) + array.group(2)

        def peel(value: str) -> Tuple[str, str]:
            suffix = ""
            pointer_const = ""  # ``*const`` matters unless it is the outermost
            while True:
                value = value.strip()
                if value.endswith(("*", "&")):
                    pointer = value[-1] + (pointer_const if suffix else "")
                    value, suffix, pointer_const = value[:-1], pointer + suffix, ""
                elif re.search(r"[*&\s]const$", value):
                    value = value[: -len("const")]
                    if value.rstrip().endswith("*"):
                        pointer_const = " const "
                    else:
                        value = "const " + value
                else:
                    return value, suffix

        base, suffix = peel(text)
        const = base.startswith("const ")
        plain = re.sub(r"^(const )+", "", peel(desugared)[0])
        rendered = self._base(re.sub(r"^(const )+", "", base), plain, params)
        if const and suffix:
            rendered = "const " + rendered
        return f"{rendered}{suffix} {name}".rstrip()

    def _parameters(self, qual_types: Sequence[str], params: Set[str]) -> List[str]:
        return [t if t == "..." else self.declare(t, "", params=params) for t in qual_types]

    # declarations

    def _add(self, namespace: str, name: str, lines: List[str], overload: str = "") -> bool:
        """Record a declaration unless its name is taken; C++ allows overloads."""
        previous = self._seen.get(name)
        if previous is not None:
            where, overloads = previous
            if where != namespace or not overload or overload in overloads:
                return False
            overloads.add(overload)
        else:
            self._seen[name] = (namespace, {overload})
        self.declarations.append(_Declaration(namespace, lines, name))
        return True

    def _skip(self, name: str, reason: object) -> None:
        entry = f"{name} ({reason})"
        if entry not in self.skipped:
            self.skipped.append(entry)

    @staticmethod
    def _identifier(name: str) -> str:
        return f'{name}_ "{name}"' if name in _RESERVED else name

    def _signatures(self, node: dict, name: str, params: Set[str]) -> List[Tuple[str, str]]:
        """Return ``(declaration, parameters)`` for each way to call a function.

        Cython has no default arguments for C++ functions, so each optional
        one becomes another overload.
        """
        function = node["type"]
        result, qual_types, noexcept = _function_type(function["qualType"])
        desugared: List[str] = []
        plain_result = ""
        if "desugaredQualType" in function:
            plain_result = _function_type(function["desugaredQualType"])[0]
        arguments = [a for a in node.get("inner", []) if a["kind"] == "ParmVarDecl"]
        desugared = [a["type"].get("desugaredQualType", "") for a in arguments]
        desugared += [""] * (len(qual_types) - len(desugared))

        rendered = []
        for qual_type, plain in zip(qual_types, desugared):
            if qual_type == "...":
                rendered.append("...")
            elif qual_type.endswith("..."):  # a parameter pack
                rendered.append("...")
            elif re.search(r"\b(basic_)?format_string<", qual_type):
                # fmt and std::format check it at compile time; a literal works.
                rendered.append("const char*")
            else:
                rendered.append(self.declare(qual_type, "", plain, params))
        head = "" if node["kind"] == "CXXConstructorDecl" else (
            self.declare(result, "", plain_result, params) + " "
        )  # fmt: skip
        tail = " except +" if self.cpp and not noexcept else ""
        required = sum(1 for a in arguments if "init" not in a) if self.cpp else len(rendered)
        if "..." in rendered:
            required = len(rendered)
        return [
            (f"{head}{name}({', '.join(rendered[:count])}){tail}", ", ".join(rendered[:count]))
            for count in range(required, len(rendered) + 1)
        ]

    def _fields(self, node: dict) -> List[str]:
        lines = []
        inner = node.get("inner", [])
        for i, child in enumerate(inner):
            if child["kind"] == "FieldDecl" and child.get("name"):
                name = self._identifier(child["name"])
                kind = child["type"]
                try:
                    lines.append(
                        self.declare(kind["qualType"], name, kind.get("desugaredQualType", ""))
                    )
                except _Unsupported as exc:
                    self._skip(f"{node.get('name', 'struct')}.{child['name']}", exc)
            elif child["kind"] == "RecordDecl" and "name" not in child:
                following = inner[i + 1] if i + 1 < len(inner) else {}
                if following.get("kind") == "FieldDecl" and not following.get("name"):
                    lines += self._fields(child)  # its members are used directly
        return lines

    def _class(self, node: dict, name: str) -> List[str]:
        access = "public" if node.get("tagUsed") != "class" else "private"
        lines: List[str] = []
        seen: Set[str] = set()
        for child in node.get("inner", []):
            kind = child["kind"]
            if kind == "AccessSpecDecl":
                access = child["access"]
            if access != "public" or child.get("isImplicit") or child.get("explicitlyDeleted"):
                continue
            member = child.get("name", "")
            try:
                if kind == "FieldDecl" and member:
                    plain = child["type"].get("desugaredQualType", "")
                    lines.append(
                        self.declare(child["type"]["qualType"], self._identifier(member), plain)
                    )
                elif kind in ("CXXConstructorDecl", "CXXMethodDecl", "CXXConversionDecl"):
                    if kind == "CXXConstructorDecl":
                        member = name
                        if "&&" in child["type"]["qualType"]:
                            continue  # move constructor
                    elif member.startswith("operator"):
                        symbol = member[len("operator") :]
                        if symbol not in _OPERATORS and symbol != " bool":
                            continue
                    for text, parameters in self._signatures(
                        child, self._identifier(member), set()
                    ):
                        if f"{member}({parameters})" in seen:
                            continue  # the const overload of the same method
                        seen.add(f"{member}({parameters})")
                        if child.get("storageClass") == "static":
                            lines.append("@staticmethod")
                        lines.append(text)
                elif kind == "FunctionTemplateDecl":
                    raise _Unsupported("template")
            except _Unsupported as exc:
                self._skip(f"{name}.{member}", exc)
        return lines

    def _record(self, node: dict, namespace: str, name: str, keyword_: str = "cdef") -> None:
        kind = "cppclass" if self.cpp else node.get("tagUsed", "struct")
        self.types.add(name)
        if not node.get("completeDefinition"):
            if name not in self._complete and name not in self._seen:
                # Defined later on, or never: then it is only used by pointer.
                self._add(namespace, name, [f"cdef {kind} {name}"])
            return
        body = self._class(node, name) if self.cpp else self._fields(node)
        bases = ""
        if self.cpp:
            known = [b["type"]["qualType"].rpartition("::")[2] for b in node.get("bases", [])
                     if b.get("access") == "public"]  # fmt: skip
            known = [b for b in known if b in self._complete]
            bases = f"({', '.join(known)})" if known else ""
        self._complete.add(name)
        forward = self._seen.pop(name, None)
        if forward is None or forward[0] == namespace:
            header = f"{keyword_} {kind} {name}{bases}:"
            self._add(namespace, name, [header, *("    " + line for line in body or ["pass"])])

    def _enum(self, node: dict, namespace: str, name: str, keyword_: str = "cdef") -> None:
        constants = [
            c["name"] for c in node.get("inner", [])
            if c["kind"] == "EnumConstantDecl" and c["name"] not in _RESERVED
        ]  # fmt: skip
        scoped = "class " if node.get("scopedEnumTag") else ""
        if not scoped:
            constants = [c for c in constants if c not in self._seen]
            for constant in constants:
                self._seen[constant] = (namespace, set())
        if name:
            self.types.add(name)
        if name or constants:
            header = " ".join(f"{keyword_} enum {scoped}{name}".split()) + ":"
            key = name or f"enum {constants[0]}"
            self._add(namespace, key, [header, *(f"    {c}" for c in constants or ["pass"])])

    def _template(self, node: dict, namespace: str) -> None:
        """Declare a function template whose parameters are all plain types."""
        params: Set[str] = set()
        order = []
        function = None
        for child in node.get("inner", []):
            if child["kind"] == "TemplateTypeParmDecl":
                if not child.get("isParameterPack"):
                    params.add(child.get("name", "_"))
                    order.append(child.get("name", "_"))
            elif child["kind"] == "FunctionDecl":
                function = function or child
            elif child["kind"].startswith(("NonTypeTemplate", "TemplateTemplate")):
                raise _Unsupported("template")
        if function is None:
            raise _Unsupported("template")
        name = node["name"]
        shown = f"{name}[{', '.join(order)}]" if order else name
        for text, parameters in self._signatures(function, shown, params):
            self._add(namespace, name, [text], overload=parameters or "()")

    def visit(self, node: dict, namespace: str = "") -> None:
        """Declare one AST node, and what is inside it for a namespace."""
        kind, name = node["kind"], node.get("name", "")
        if node.get("isImplicit"):
            return
        if kind in ("NamespaceDecl", "LinkageSpecDecl"):
            if kind == "NamespaceDecl":
                if not name or re.search(r"^_|(^|_)(detail|details|internal|impl)$", name):
                    return
                if not node.get("isInline"):
                    namespace = f"{namespace}::{name}" if namespace else name
            for child in node.get("inner", []):
                self.visit(child, namespace)
            return
        if not name:
            if kind in ("RecordDecl", "CXXRecordDecl", "EnumDecl"):
                self._anonymous[node["id"]] = node
                if kind == "EnumDecl":
                    self._enum(node, namespace, "")
            return
        if name.startswith("__") or name.startswith("operator"):
            return
        try:
            self._visit_named(node, namespace, kind, name)
        except _Unsupported as exc:
            self._skip(name, exc)

    def _visit_named(self, node: dict, namespace: str, kind: str, name: str) -> None:
        if kind in ("RecordDecl", "CXXRecordDecl"):
            if name in _RESERVED:
                raise _Unsupported("reserved word")
            self._record(node, namespace, name)
        elif kind == "EnumDecl":
            self._enum(node, namespace, name)
        elif kind in ("TypedefDecl", "TypeAliasDecl"):
            owned = self._anonymous.get(_first_decl_id(node))
            qual_type = node["type"]["qualType"]
            if owned is not None and not re.search(r"[*\[(]", qual_type.replace("(unnamed", "")):
                if owned["kind"] == "EnumDecl":
                    self.declarations = [
                        d for d in self.declarations if not self._is_enum(d, owned)
                    ]
                    for constant in owned.get("inner", []):
                        self._seen.pop(constant.get("name", ""), None)
                    self._enum(owned, namespace, name, "ctypedef")
                else:
                    self._record(owned, namespace, name, "cdef" if self.cpp else "ctypedef")
            elif re.sub(r"^(struct|union|enum|class) ", "", qual_type) != name:
                text = self.declare(qual_type, name, node["type"].get("desugaredQualType", ""))
                self._add(namespace, name, [f"ctypedef {text}"])
                self.types.add(name)
        elif kind == "FunctionDecl":
            if name in _RESERVED and self.cpp:
                raise _Unsupported("reserved word")
            for text, parameters in self._signatures(node, self._identifier(name), set()):
                overload = (parameters or "()") if self.cpp else ""
                self._add(namespace, name, [text], overload=overload)
        elif kind == "FunctionTemplateDecl":
            self._template(node, namespace)
        elif kind == "ClassTemplateDecl":
            raise _Unsupported("template")
        elif kind == "VarDecl" and name not in _RESERVED:
            text = self.declare(
                node["type"]["qualType"], name, node["type"].get("desugaredQualType", "")
            )
            self._add(namespace, name, [text])

    @staticmethod
    def _is_enum(declaration: _Declaration, node: dict) -> bool:
        first = next((c["name"] for c in node.get("inner", []) if c.get("name")), None)
        return declaration.name == f"enum {first}"

    def add_constants(self, constants: Dict[str, str]) -> None:
        for name, ctype in constants.items():
            if name not in _RESERVED:
                self._add("", name, [f"{ctype} {name}"])

    def render(self, header: str, name: str) -> Tuple[str, Dict[int, Tuple[_Declaration, int]]]:
        """Return the ``.pxd`` and which declaration each of its lines belongs to."""
        lines = ["# distutils: language = c++"] if self.cpp else []
        lines += [f"# Generated by zyng from {header}.", f"# Regenerate with: zyng gen-stubs {name}"]
        lines += [""] + [f"from {m} cimport {n}" for m, n in sorted(self.imports)]
        origin: Dict[int, Tuple[_Declaration, int]] = {}
        namespace = None
        for declaration in self.declarations:
            if declaration.namespace != namespace:
                namespace = declaration.namespace
                scope = f' namespace "{namespace}"' if namespace else ""
                lines += ["", f'cdef extern from "{header}"{scope} nogil:']
            for i, line in enumerate(declaration.lines):
                lines.append("    " + line)
                origin[len(lines)] = (declaration, i)
        if self.skipped:
            lines += ["", "# Not included, because Cython has no equivalent:"]
            lines += [f"#   {entry}" for entry in self.skipped]
        return "\n".join(lines) + "\n", origin


def _first_decl_id(node: object) -> str:
    """Return the id of the declaration a typedef's type refers to."""
    if isinstance(node, dict):
        if isinstance(node.get("decl"), dict):
            return node["decl"].get("id", "")
        return next(filter(None, map(_first_decl_id, node.get("inner", []))), "")
    return ""


def _rejected_lines(pxd: Path, cpp: bool, cwd: Path) -> Optional[Set[int]]:
    """Cythonize a module that cimports ``pxd``; return the lines with errors.

    Returns None when Cython failed without pointing at a line of the file.
    """
    probe = cwd / "zyng_probe.pyx"
    probe.write_text(f"cimport {pxd.stem}\n", encoding="utf-8")
    argv = [sys.executable, "-m", "cython", "-3", "-I", str(pxd.parent), str(probe)]
    result = subprocess.run(
        argv + (["--cplus"] if cpp else []), cwd=cwd, capture_output=True, text=True,
        encoding="utf-8", errors="replace", env={**os.environ, "PYTHONUTF8": "1"},
    )  # fmt: skip
    if result.returncode == 0:
        return set()
    pattern = re.escape(pxd.name) + r":(\d+):\d+:"
    found = {int(n) for n in re.findall(pattern, result.stdout + result.stderr)}
    return found or None


def _check(writer: _Writer, header: str, name: str, pxd: Path, cwd: Path) -> None:
    """Write ``pxd``, dropping declarations until Cython accepts the rest."""
    for _ in range(20):
        text, origin = writer.render(header, name)
        pxd.write_text(text, encoding="utf-8")
        rejected = _rejected_lines(pxd, writer.cpp, cwd)
        if rejected == set():
            return
        hits = [origin[n] for n in rejected or () if n in origin]
        if not hits:
            break
        for declaration, index in sorted(hits, key=lambda hit: -hit[1]):
            if index == 0 or len(declaration.lines) <= 2:
                if declaration in writer.declarations:
                    writer.declarations.remove(declaration)
                    writer._skip(declaration.name, "rejected by Cython")
            else:
                line = declaration.lines.pop(index).strip()
                writer._skip(f"{declaration.name}: {line}", "rejected by Cython")
                if declaration.lines[index - 1].strip() == "@staticmethod":
                    declaration.lines.pop(index - 1)
    raise RuntimeError(f"Cython does not accept the declarations generated from {header}")


def generate(
    zig: Sequence[str],
    include_dir: Path,
    name: str,
    header: Optional[Path] = None,
    target: Optional[str] = None,
) -> Stub:
    """Generate the ``.pxd`` for a vendored library.

    Args:
        zig: Command that runs zig.
        include_dir: The library's include directory (``include/<name>``), where
            the ``.pxd`` is written too.
        name: The library's name; :func:`module_name` of it is what to cimport.
        header: Header to read. Defaults to :func:`default_header`'s pick.
        target: zig target triple the project is compiled for.

    Raises:
        RuntimeError: If no header can be chosen, zig cannot compile it, or
            nothing in it can be used from Cython.
    """
    header_path = header if header is not None else default_header(include_dir, name)
    if not header_path.is_file():
        raise RuntimeError(f"no such header: {header_path}")
    relative = header_path.relative_to(include_dir).as_posix()
    pxd = include_dir / f"{module_name(name)}.pxd"
    problem = f"found nothing usable from Cython in {relative}"

    with tempfile.TemporaryDirectory(prefix="zyng-stub-") as scratch:
        cwd = Path(scratch)
        # A .h can be either language: C++ is what does not compile as C.
        for cpp in (False, True) if header_path.suffix == ".h" else (True,):
            argv = _clang(zig, cpp, include_dir.resolve(), relative, target, cwd)
            nodes, errors = _read_ast(argv, include_dir, cwd)
            if errors:
                problem = f"zig cannot compile {relative}:\n" + "\n".join(errors[:5])
                continue
            writer = _Writer(cpp)
            for node in nodes:
                writer.visit(node)
            if not writer.declarations:
                continue
            writer.add_constants(_read_constants(argv, include_dir, cwd))
            draft = cwd / pxd.name
            _check(writer, relative, name, draft, cwd)
            if writer.declarations:
                pxd.write_text(draft.read_text(encoding="utf-8"), encoding="utf-8")
                names = [d.name for d in writer.declarations if " " not in d.name]
                functions = [
                    d.name for d in writer.declarations
                    if len(d.lines) == 1 and "(" in d.lines[0] and "ctypedef" not in d.lines[0]
                ]  # fmt: skip
                classes = [d.name for d in writer.declarations if "cppclass" in d.lines[0]]
                same = [n for n in functions + classes if n.lower() == pxd.stem.lower()]
                example = (same + functions + classes + names)[0]
                return Stub(pxd, pxd.stem, relative, list(dict.fromkeys(names)), example, len(writer.skipped))
    raise RuntimeError(problem)
