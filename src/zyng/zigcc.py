"""``zig cc`` / ``zig c++`` as a drop-in ``cc`` / ``c++``.

zig rejects a number of flags that real build systems pass. :func:`translate`
rewrites or drops them; the ``zyng-cc``, ``zyng-cxx``, ``zyng-ar`` and
``zyng-ranlib`` console scripts (or ``python -m zyng.zigcc cc|c++|ar|ranlib``)
then exec the zig binary with the result.

This runs once per compiled file, so it imports only the standard library and
defers anything it doesn't always need.

Environment:
    ZYNG_ZIG: path to the zig binary to use.
    ZYNG_TARGET: zig target triple, used when the command line has no ``-target``.
    ZYNG_CC_NO_WERROR: ``1`` ignores ``-Werror``. Set for dependencies, whose
        authors tested with other compilers, which warn about other things.
    ZYNG_CC_VERBOSE: ``1`` prints the final command to stderr.

``-Wl,--exclude-libs,ALL`` is dropped without a warning: uv-managed Pythons put
it in every extension link, where zig fails on it. It only stops symbols from
static libraries being exported, so without it those stay visible in the built
shared library. Naming specific libraries does warn.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Iterator, List, Optional, Sequence, Tuple

#: Driver flags whose next argument is a value, never to be read as a flag.
_VALUE_FLAGS = frozenset(
    "-o -I -L -D -U -l -u -x -z -include -imacros -isystem -iquote -idirafter -isysroot "
    "-iprefix -iwithprefix -MF -MT -MQ -T -F -framework -iframework -arch -target --target "
    "--sysroot --param -mllvm -Xclang -Xassembler -Xpreprocessor -Xlinker".split()
)

#: Linker options whose next element is a value.
_LINKER_VALUE_FLAGS = frozenset(
    "-z -Map --Map --exclude-libs --dynamic-list -rpath --rpath -rpath-link -soname "
    "--soname -h -o -T --script --version-script -L -l -e --entry -u --undefined "
    "--defsym --package-metadata -init -fini --wrap -f -F".split()
)

#: With any of these, nothing gets linked.
_NO_LINK_FLAGS = frozenset("-c -S -E -M -MM -fsyntax-only".split())

_OPENMP_LINK_FLAGS = ("-fopenmp", "-lgomp", "-lomp", "-liomp5")

_OPENMP_HINT = (
    "zyng-cc: hint: zig ships no OpenMP runtime (omp.h, libomp, libgomp); provide one "
    "with -I/-L or build without OpenMP (a -shared link can succeed and fail at load time)."
)


def _walk(argv: Sequence[str]) -> Iterator[Tuple[str, Optional[str]]]:
    """Yield ``(arg, value)``; ``value`` is None unless ``arg`` takes the next one."""
    args = iter(argv)
    for arg in args:
        yield arg, next(args, None) if arg in _VALUE_FLAGS else None


def _linker_verdicts(elements: Sequence[str]) -> Tuple[List[bool], List[str]]:
    """Decide which linker elements to keep, looking at them as one stream."""
    keep = [True] * len(elements)
    warnings = []
    i = 0
    while i < len(elements):
        name, eq, value = elements[i].partition("=")
        size = 1
        if not eq and name in _LINKER_VALUE_FLAGS and i + 1 < len(elements):
            value, size = elements[i + 1], 2
        drop = (
            name in ("-Bsymbolic-functions", "-Map", "--Map", "-zpack-relative-relocs")
            or (name == "-z" and value == "pack-relative-relocs")
            or name == "--package-metadata"  # a distro-only ELF note
            # In every uv-managed Python's LDSHARED: warning would be noise.
            or (name == "--exclude-libs" and value == "ALL")
        )
        if name == "--dynamic-list" or (name == "--exclude-libs" and value != "ALL"):
            drop = True
            shown = ",".join(elements[i : i + size])
            warnings.append(
                f"zyng-cc: warning: dropped -Wl,{shown} (zig's linker lacks it); "
                "the exported symbols may differ."
            )
        if drop:
            keep[i : i + size] = [False] * size
        i += size
    return keep, warnings


def _rewrite_preprocessor(arg: str) -> List[str]:
    """Lift ``-D``/``-U`` out of a ``-Wp,`` group; zig accepts them only as driver flags."""
    lifted, rest = [], []
    parts = iter(arg[len("-Wp,") :].split(","))
    for part in parts:
        if part in ("-D", "-U"):
            lifted.append(part + next(parts, ""))
        elif part.startswith(("-D", "-U")):
            lifted.append(part)
        else:
            rest.append(part)
    return lifted + (["-Wp," + ",".join(rest)] if rest else [])


def _rewrite_flag(arg: str) -> List[str]:
    """Return what a single driver flag (or input file) becomes."""
    if arg.startswith("-flto=") and (arg[6:] in ("auto", "jobserver") or arg[6:].isdigit()):
        return ["-flto"]
    if arg == "-march=armv8-a":  # an architecture, where zig only knows CPUs
        return ["-mcpu=baseline"]
    # zig spells CPU names with underscores: x86_64_v3, skylake_avx512.
    match = re.fullmatch(r"(-march=|-mcpu=)([a-z0-9]+(?:-[a-z0-9]+)+)", arg)
    if match and not match[2].startswith("armv"):
        return [match[1] + match[2].replace("-", "_")]
    if arg.startswith("-Wp,"):
        return _rewrite_preprocessor(arg)
    if arg.startswith(("-mtune=", "-specs=")) or arg == "-static-libgcc":
        return []
    return [arg]


def _rewrite(argv: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Apply the flag rules, without adding any defaults."""
    # Each entry is a list of output args, or ("-Wl" | "-Xlinker", start, end)
    # pointing into ``linker`` -- filtered only once all of it is known, since
    # an option and its value may arrive in separate -Wl/-Xlinker arguments.
    entries: list = []
    linker: List[str] = []
    for arg, value in _walk(argv):
        if arg.startswith("-Wl,"):
            elements = arg[4:].split(",")
            entries.append(("-Wl", len(linker), len(linker) + len(elements)))
            linker += elements
        elif arg == "-Xlinker" and value is not None:
            entries.append(("-Xlinker", len(linker), len(linker) + 1))
            linker.append(value)
        elif arg == "-z" and value == "pack-relative-relocs":
            continue
        elif value is not None:
            entries.append([arg, value])
        else:
            entries.append(_rewrite_flag(arg))

    keep, warnings = _linker_verdicts(linker)
    result: List[str] = []
    for entry in entries:
        if isinstance(entry, list):
            result += entry
            continue
        kind, start, end = entry
        kept = [linker[i] for i in range(start, end) if keep[i]]
        if not kept:
            continue
        result += ["-Xlinker", kept[0]] if kind == "-Xlinker" else ["-Wl," + ",".join(kept)]
    return result, warnings


def _name_language(argv: Sequence[str], tool: str) -> List[str]:
    """State the language of stdin and ``.i``/``.ii`` inputs with ``-x``.

    For those inputs zig forwards ``-mcpu``/``-march`` to clang unchanged and
    fails ("unsupported option '-mcpu='"); with an explicit ``-x`` it works.
    """
    result: List[str] = []
    explicit = False
    for arg, value in _walk(argv):
        if arg.startswith("-x"):
            explicit = (value or arg[2:]) != "none"
        language = None
        if not explicit and value is None:
            if arg == "-":
                language = "c++" if tool == "c++" else "c"
            elif not arg.startswith("-") and arg.endswith((".i", ".ii")):
                language = "c++" if arg.endswith(".ii") else "c"
        if language:
            result += ["-x", language, arg, "-x", "none"]
        else:
            result += [arg] if value is None else [arg, value]
    return result


def _has_target(argv: Sequence[str]) -> bool:
    return any(a in ("-target", "--target") or a.startswith("--target=") for a, _ in _walk(argv))


#: glibc's own libraries, named by path (CMake's find_library does that).
_HOST_LIBC = re.compile(r"(?:/usr)?/lib(?:64|/[\w-]+-linux-gnu)?/lib(c|m|dl|rt|pthread|util)\.(?:so|a)(?:\.\d+)?")


def _unpin_target(target: str) -> str:
    """Drop the glibc version, as in ``x86_64-linux-gnu.2.28``."""
    return re.sub(r"(-gnu\w*)\.[\d.]+$", r"\1", target)


def _is_query(argv: Sequence[str]) -> bool:
    """Whether zig hands ``argv`` straight to clang, which rejects a glibc version."""
    flags = [arg for arg, _ in _walk(argv)]
    return flags == ["-v"] or any(a == "-dumpmachine" or a.startswith("-print-") for a in flags)


def _links_openmp(argv: Sequence[str]) -> bool:
    wants_openmp, has_input = False, False
    for arg, value in _walk(argv):
        if arg in _NO_LINK_FLAGS:
            return False
        flag = f"-l{value}" if arg == "-l" else arg
        if flag in _OPENMP_LINK_FLAGS or flag.startswith("-fopenmp="):
            wants_openmp = True
        elif not arg.startswith(("-", "@")):
            has_input = True
    return wants_openmp and has_input


def translate(
    argv: Sequence[str],
    tool: str,
    target: Optional[str] = None,
    response: Sequence[str] = (),
) -> Tuple[List[str], List[str]]:
    """Turn a gcc/clang-style command line into one ``zig cc``/``zig c++`` accepts.

    Args:
        argv: Arguments, without the compiler name.
        tool: ``"cc"`` or ``"c++"``.
        target: Target triple to use if ``argv`` names none.
        response: Arguments found in ``@file`` response files; they influence
            the defaults but are not part of the returned command line.

    Returns:
        The new arguments and the warnings to print.
    """
    args, warnings = _rewrite(argv)
    if target and not _has_target([*args, *response]):
        args = ["-target", _unpin_target(target) if _is_query(args) else target, *args]
        # The host's copies are for its own, newer glibc: use zig's.
        args = [_HOST_LIBC.sub(r"-l\1", a) if _HOST_LIBC.fullmatch(a) else a for a in args]
    everything = [*args, *_rewrite(response)[0]]
    flags = [arg for arg, _ in _walk(everything)]

    defaults = []
    # zig cc traps on undefined behaviour unless optimising; no gcc/clang does.
    if not any(f.startswith("-fsanitize=") for f in flags):
        defaults.append("-fno-sanitize=undefined")
    cpu_chosen = any(f.startswith(("-march=", "-mcpu=")) for f in flags)
    # Without a target or CPU, zig builds for this machine's CPU: not portable.
    if not cpu_chosen and not _has_target(everything):
        defaults.append("-mcpu=baseline")
        cpu_chosen = True
    if cpu_chosen:
        args = _name_language(args, tool)

    if _links_openmp(everything):
        warnings.append(_OPENMP_HINT)
    return defaults + args, warnings


def multiarch(target: Optional[str] = None) -> str:
    """Answer ``-print-multiarch``, which zig doesn't implement.

    Args:
        target: zig target triple; the host if None or ``native``.

    Returns:
        E.g. ``"x86_64-linux-gnu"``; empty for non-Linux targets.
    """
    parts = (target or "native").split("-")
    arch = parts[0]
    system = parts[1] if len(parts) > 1 else "native"
    abi = parts[2].split(".")[0] if len(parts) > 2 else None
    if system.split(".")[0] == "native":
        system = "linux" if sys.platform.startswith("linux") else sys.platform
    if system.split(".")[0] != "linux":
        return ""
    if arch == "native" or abi in (None, "native"):
        import platform

        if arch == "native":
            machine = platform.machine().lower()
            arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
        if abi in (None, "native"):
            abi = "gnu" if platform.libc_ver()[0] == "glibc" else "musl"
    arch = {"x86": "i386"}.get(arch, arch)
    return f"{arch}-linux-{abi}"


def find_zig() -> str:
    """Return the path of the zig binary to run; exit with an error if there is none.

    Order: ``$ZYNG_ZIG``, the importable ``ziglang`` package, then the shared
    ``uv tool install ziglang`` env. Nothing gets installed here.
    """
    configured = os.environ.get("ZYNG_ZIG")
    if configured:
        if os.path.isfile(configured):
            return configured
        sys.exit(f"zyng-cc: ZYNG_ZIG={configured!r} is not a file.")

    exe = "zig.exe" if sys.platform == "win32" else "zig"
    try:
        import ziglang
    except ImportError:
        pass
    else:
        path = os.path.join(os.path.dirname(ziglang.__file__), exe)
        if os.path.isfile(path):
            return path

    import glob
    import subprocess

    try:
        tool_dir = subprocess.run(
            ["uv", "tool", "dir"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        tool_dir = ""
    if tool_dir:
        lib = "Lib" if sys.platform == "win32" else os.path.join("lib", "python*")
        pattern = os.path.join(
            glob.escape(tool_dir), "ziglang", lib, "site-packages", "ziglang", exe
        )
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    sys.exit(
        "zyng-cc: zig not found. Set ZYNG_ZIG to the zig binary, or run "
        "'uv tool install ziglang'."
    )


# zig's response-file syntax: quotes group, backslashes are literal except \" .
_RESPONSE_PART = re.compile(r'\s+|"((?:\\"|[^"])*)"|\'([^\']*)\'|([^\s"\']+)|(.)')


def _split_response(text: str) -> List[str]:
    """Split a response file the way zig does."""
    tokens: List[str] = []
    current: Optional[str] = None
    for match in _RESPONSE_PART.finditer(text):
        if match[0].isspace():
            if current is not None:
                tokens.append(current)
            current = None
            continue
        if match[1] is not None:
            part = match[1].replace('\\"', '"')
        else:
            part = match[2] if match[2] is not None else match[0]
        current = (current or "") + part
    if current is not None:
        tokens.append(current)
    return tokens


def _translate_responses(argv: Sequence[str]) -> Tuple[List[str], List[str], List[str], List[str]]:
    """Replace each ``@file`` holding a flag zig rejects with a translated temp file.

    Returns ``(argv, tokens_of_all_response_files, temp_files, warnings)``.
    """
    result: List[str] = []
    response: List[str] = []
    temps: List[str] = []
    warnings: List[str] = []
    for arg, value in _walk(argv):
        if value is not None:
            result += [arg, value]
            continue
        if arg.startswith("@") and os.path.isfile(arg[1:]):
            with open(arg[1:], encoding="utf-8", errors="surrogateescape") as handle:
                tokens = _split_response(handle.read())
            response += tokens
            new_tokens, new_warnings = _rewrite(tokens)
            warnings += new_warnings
            if new_tokens != tokens:
                import tempfile

                fd, path = tempfile.mkstemp(prefix="zyng-cc-", suffix=".rsp")
                with open(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
                    for token in new_tokens:
                        # Trailing backslashes stay outside the quotes, where
                        # they would escape the closing one.
                        if not token or re.search(r"""[\s"']""", token):
                            body = token.rstrip("\\")
                            tail = token[len(body) :]
                            token = '"' + body.replace('"', '\\"') + '"' + tail
                        handle.write(token + "\n")
                temps.append(path)
                arg = "@" + path
        result.append(arg)
    return result, response, temps, warnings


def _exec(command: List[str], temps: Sequence[str] = ()) -> int:
    """Run ``command``, replacing this process where possible."""
    if os.environ.get("ZYNG_CC_VERBOSE") == "1":
        import shlex

        print(shlex.join(command), file=sys.stderr, flush=True)
    if sys.platform != "win32" and not temps:
        os.execv(command[0], command)
    import subprocess

    try:
        code = subprocess.call(command)
    finally:
        for path in temps:
            os.remove(path)
    return code if code >= 0 else 128 - code


def _compile(tool: str, argv: Sequence[str]) -> int:
    target = os.environ.get("ZYNG_TARGET") or None
    if os.environ.get("ZYNG_CC_NO_WERROR") == "1":
        argv = [arg for arg in argv if arg != "-Werror"]
    argv, response, temps, warnings = _translate_responses(argv)
    everything = [*argv, *response]
    if any(arg == "-print-multiarch" for arg, _ in _walk(everything)):
        for arg, value in _walk(everything):
            if arg in ("-target", "--target"):
                target = value
            elif arg.startswith("--target="):
                target = arg.partition("=")[2]
        print(multiarch(target))
        for path in temps:
            os.remove(path)
        return 0
    args, more_warnings = translate(argv, tool, target=target, response=response)
    for warning in warnings + more_warnings:
        print(warning, file=sys.stderr, flush=True)
    return _exec([find_zig(), tool, *args], temps)


def cc() -> None:
    """Console script ``zyng-cc``."""
    sys.exit(_compile("cc", sys.argv[1:]))


def cxx() -> None:
    """Console script ``zyng-cxx``."""
    sys.exit(_compile("c++", sys.argv[1:]))


def ar() -> None:
    """Console script ``zyng-ar``."""
    sys.exit(_exec([find_zig(), "ar", *sys.argv[1:]]))


def ranlib() -> None:
    """Console script ``zyng-ranlib``."""
    sys.exit(_exec([find_zig(), "ranlib", *sys.argv[1:]]))


def main() -> None:
    """``python -m zyng.zigcc cc|c++|ar|ranlib [args...]``."""
    tools = {"cc": cc, "c++": cxx, "ar": ar, "ranlib": ranlib}
    if len(sys.argv) < 2 or sys.argv[1] not in tools:
        sys.exit("usage: python -m zyng.zigcc cc|c++|ar|ranlib [args...]")
    tool = sys.argv.pop(1)
    tools[tool]()


if __name__ == "__main__":
    main()
