"""Tests for zyng.zigcc: the flag rules, the defaults, and a few real compiles."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from zyng import zigcc
from zyng.zigcc import translate

#: What translate() prepends when nothing on the command line says otherwise.
DEFAULTS = ["-fno-sanitize=undefined", "-mcpu=baseline"]


def _rewritten(*argv: str):
    args, warnings = translate(list(argv), "cc")
    assert args[: len(DEFAULTS)] == DEFAULTS
    return args[len(DEFAULTS) :], warnings


@pytest.mark.parametrize(
    "argv, expected",
    [
        (["-flto=auto"], ["-flto"]),
        (["-flto=8"], ["-flto"]),
        (["-flto=jobserver"], ["-flto"]),
        (["-flto=thin"], ["-flto=thin"]),
        (["-Wp,-DA"], ["-DA"]),
        (["-Wp,-DA=1,-UB"], ["-DA=1", "-UB"]),
        (["-Wp,-D,A=2"], ["-DA=2"]),
        (["-Wp,-MD,dep.d,-DA"], ["-DA", "-Wp,-MD,dep.d"]),
        (["-mtune=generic"], []),
        (["-specs=/usr/lib/rpm/x"], []),
        (["-static-libgcc"], []),
        (["-Wl,-Bsymbolic-functions"], []),
        (["-Wl,-z,pack-relative-relocs"], []),
        (["-z", "pack-relative-relocs"], []),
        (["-z", "now"], ["-z", "now"]),
        (["-Wl,-Map=x.map"], []),
        (["-Wl,-Map,x.map"], []),
        (["-Wl,-z,now,-z,pack-relative-relocs,-O1"], ["-Wl,-z,now,-O1"]),
        (["-Wl,-Bsymbolic-functions,-rpath,/x"], ["-Wl,-rpath,/x"]),
        (["-Wl,-z", "-Wl,pack-relative-relocs"], []),
        (["-Wl,-Map", "-Wl,x.map", "-Wl,-O1"], ["-Wl,-O1"]),
        (["-Xlinker", "-Bsymbolic-functions"], []),
        (["-Xlinker", "-z", "-Xlinker", "pack-relative-relocs"], []),
        (["-Xlinker", "-z", "-Xlinker", "now"], ["-Xlinker", "-z", "-Xlinker", "now"]),
        (["-Wl,-z,noexecstack", "-Wl,--exclude-libs,ALL"], ["-Wl,-z,noexecstack"]),
        (["-Wl,--exclude-libs=ALL"], []),
        (["-Xlinker", "--exclude-libs", "-Xlinker", "ALL"], []),
    ],
)
def test_rewrite_rules(argv, expected) -> None:
    assert _rewritten(*argv) == (expected, [])


@pytest.mark.parametrize(
    "gcc, zig",
    [
        ("-march=x86-64", "-march=x86_64"),
        ("-march=x86-64-v2", "-march=x86_64_v2"),
        ("-march=x86-64-v3", "-march=x86_64_v3"),
        ("-march=x86-64-v4", "-march=x86_64_v4"),
    ],
)
def test_march_spelling(gcc: str, zig: str) -> None:
    assert translate([gcc], "cc")[0] == ["-fno-sanitize=undefined", zig]


@pytest.mark.parametrize(
    "argv, left",
    [
        (["-Wl,--exclude-libs,libfoo.a,-O1"], ["-Wl,-O1"]),
        (["-Wl,--exclude-libs=libfoo.a"], []),
        (["-Wl,--dynamic-list=syms"], []),
        (["-Xlinker", "--dynamic-list", "-Xlinker", "syms"], []),
    ],
)
def test_semantic_drops_warn(argv, left) -> None:
    args, warnings = _rewritten(*argv)
    assert args == left
    assert len(warnings) == 1 and "dropped -Wl," in warnings[0]


@pytest.mark.parametrize(
    "flag", ["-o", "-I", "-L", "-D", "-x", "-include", "-isystem", "-MF", "-MT", "-MQ", "-T"]
)
@pytest.mark.parametrize("value", ["-mtune=x", "-Wl,-Map=y", "-flto=auto", "-march=x86-64"])
def test_values_are_never_mangled(flag: str, value: str) -> None:
    assert _rewritten(flag, value) == ([flag, value], [])


def test_linker_values_are_never_mangled() -> None:
    argv = ["-Wl,-rpath,-Map", "-Wl,-soname,-Bsymbolic-functions"]
    assert _rewritten(*argv) == (argv, [])


@pytest.mark.parametrize(
    "argv", [["-march=native"], ["-mcpu=baseline"], ["-target", "x86_64-linux-gnu"],
             ["--target=aarch64-linux-gnu"]]
)
def test_no_baseline_when_cpu_or_target_is_chosen(argv) -> None:
    assert translate(argv, "cc")[0] == ["-fno-sanitize=undefined", *argv]


def test_env_target_is_added_only_without_one() -> None:
    assert translate(["-c"], "cc", target="aarch64-linux-gnu")[0] == [
        "-fno-sanitize=undefined", "-target", "aarch64-linux-gnu", "-c"
    ]
    argv = ["-target", "x86_64-windows-gnu"]
    assert translate(argv, "cc", target="aarch64-linux-gnu")[0][1:] == argv


def test_explicit_sanitizer_is_left_alone() -> None:
    assert translate(["-fsanitize=undefined"], "cc")[0] == [
        "-mcpu=baseline", "-fsanitize=undefined"
    ]


def test_response_tokens_steer_the_defaults() -> None:
    response = ["-march=native", "-fsanitize=address"]
    assert translate(["@x"], "cc", response=response)[0] == ["@x"]


@pytest.mark.parametrize(
    "tool, argv, expected",
    [
        ("cc", ["-E", "-"], ["-E", "-x", "c", "-", "-x", "none"]),
        ("c++", ["-E", "-"], ["-E", "-x", "c++", "-", "-x", "none"]),
        ("cc", ["-c", "a.i"], ["-c", "-x", "c", "a.i", "-x", "none"]),
        ("cc", ["-c", "a.ii"], ["-c", "-x", "c++", "a.ii", "-x", "none"]),
        ("cc", ["-xc", "-E", "-"], ["-xc", "-E", "-"]),
        ("cc", ["-x", "c", "-c", "a.i"], ["-x", "c", "-c", "a.i"]),
        ("cc", ["-o", "a.i", "a.c"], ["-o", "a.i", "a.c"]),
    ],
)
def test_language_is_named_for_stdin_and_preprocessed_input(tool, argv, expected) -> None:
    assert translate(argv, tool)[0][len(DEFAULTS) :] == expected


@pytest.mark.parametrize(
    "argv",
    [["-fopenmp", "a.o"], ["a.o", "-lgomp"], ["a.o", "-l", "omp"], ["-shared", "-fopenmp", "a.c"]],
)
def test_openmp_link_gets_a_hint_and_keeps_the_flag(argv) -> None:
    args, warnings = _rewritten(*argv)
    assert args == argv
    assert len(warnings) == 1 and "OpenMP" in warnings[0]


@pytest.mark.parametrize(
    "argv",
    [["-fopenmp", "-c", "a.c"], ["-fopenmp", "--version"], ["-fopenmp-simd", "a.o"], ["-lompi", "a.o"]],
)
def test_no_openmp_hint_without_needing_the_runtime(argv) -> None:
    assert _rewritten(*argv)[1] == []


@pytest.mark.parametrize(
    "target, expected",
    [
        ("x86_64-linux-gnu", "x86_64-linux-gnu"),
        ("aarch64-linux-gnu.2.28", "aarch64-linux-gnu"),
        ("x86-linux-musl", "i386-linux-musl"),
        ("arm-linux-gnueabihf", "arm-linux-gnueabihf"),
        ("x86_64-windows-gnu", ""),
        ("aarch64-macos", ""),
    ],
)
def test_multiarch(target: str, expected: str) -> None:
    assert zigcc.multiarch(target) == expected


def test_print_multiarch_does_not_run_zig(monkeypatch, capsys) -> None:
    monkeypatch.delenv("ZYNG_TARGET", raising=False)
    monkeypatch.setattr(zigcc, "find_zig", lambda: pytest.fail("zig was needed"))
    argv = ["-target", "aarch64-linux-gnu", "-print-multiarch"]
    assert zigcc._compile("cc", argv) == 0
    assert capsys.readouterr().out == "aarch64-linux-gnu\n"


def test_split_response_matches_zig_quoting() -> None:
    text = 'C:\\a\\b.o "sp ace/x.o" \'-DA=1 2\' "-DS=\\"q\\"" x"y z"w\n'
    assert zigcc._split_response(text) == [
        "C:\\a\\b.o", "sp ace/x.o", "-DA=1 2", '-DS="q"', "xy zw"
    ]


def test_response_file_rewritten_only_when_needed(tmp_path: Path) -> None:
    clean = tmp_path / "clean.rsp"
    clean.write_text('-c "a b.c"\n')
    assert zigcc._translate_responses([f"@{clean}"])[::2] == ([f"@{clean}"], [])

    dirty = tmp_path / "dirty.rsp"
    dirty.write_text('-mtune=generic -c "a b.c" "-DS=\\"q\\""\n')
    argv, _, temps, _ = zigcc._translate_responses([f"@{dirty}", "-o", "@name"])
    try:
        assert argv == [f"@{temps[0]}", "-o", "@name"]
        written = zigcc._split_response(Path(temps[0]).read_text())
        assert written == ["-c", "a b.c", '-DS="q"']
    finally:
        os.remove(temps[0])


def test_response_file_is_written_quoting_only_when_needed(tmp_path: Path) -> None:
    rsp = tmp_path / "w.rsp"
    rsp.write_text('-mtune=generic -LC:\\libs\\ "a b" -o x\n')
    temps = zigcc._translate_responses([f"@{rsp}"])[2]
    try:
        assert Path(temps[0]).read_text() == '-LC:\\libs\\\n"a b"\n-o\nx\n'
    finally:
        os.remove(temps[0])


def test_find_zig_env_override(monkeypatch, tmp_path: Path) -> None:
    fake = tmp_path / "zig"
    fake.write_text("")
    monkeypatch.setenv("ZYNG_ZIG", str(fake))
    assert zigcc.find_zig() == str(fake)
    monkeypatch.setenv("ZYNG_ZIG", str(tmp_path / "missing"))
    with pytest.raises(SystemExit, match="is not a file"):
        zigcc.find_zig()


def test_find_zig_without_any_zig_exits(monkeypatch) -> None:
    monkeypatch.delenv("ZYNG_ZIG", raising=False)
    monkeypatch.setitem(sys.modules, "ziglang", None)

    def no_uv(*args, **kwargs):
        raise FileNotFoundError("uv")

    monkeypatch.setattr(subprocess, "run", no_uv)
    with pytest.raises(SystemExit, match="zig not found"):
        zigcc.find_zig()


# --- real compiles -----------------------------------------------------------


def _installed_zig():
    try:
        return zigcc.find_zig()
    except SystemExit:
        return None


ZIG = _installed_zig()
needs_zig = pytest.mark.skipif(ZIG is None, reason="zig is not installed")
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux/ELF only")


def _shim(cwd: Path, *argv: str, tool: str = "cc", stdin: str = ""):
    env = {k: v for k, v in os.environ.items() if k != "ZYNG_TARGET"}
    env["ZYNG_ZIG"] = ZIG
    return subprocess.run(
        [sys.executable, "-m", "zyng.zigcc", tool, *argv],
        cwd=cwd, env=env, input=stdin, capture_output=True, text=True,
    )


@needs_zig
def test_real_compile_with_distro_flags(tmp_path: Path) -> None:
    (tmp_path / "m.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "flags.rsp").write_text('-mtune=generic -Wp,-DX=1 "m.c"\n')
    proc = _shim(
        tmp_path, "-O2", "-flto=auto", "-Wp,-D_FORTIFY_SOURCE=2", "-Wl,-z,relro",
        "-Wl,-z,pack-relative-relocs", "-Wl,-Bsymbolic-functions", "-Wl,-Map=m.map",
        "@flags.rsp", "-o", "m",
    )
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "m").exists()


@needs_zig
@linux_only
def test_real_signed_overflow_does_not_trap_without_optimisation(tmp_path: Path) -> None:
    (tmp_path / "ub.c").write_text(
        "#include <limits.h>\n#include <stdio.h>\n"
        'int main(int c, char **v) { int x = INT_MAX; x += c; printf("%d\\n", x); return 0; }\n'
    )
    assert _shim(tmp_path, "-O0", "ub.c", "-o", "ub").returncode == 0
    run = subprocess.run([str(tmp_path / "ub")], capture_output=True, text=True)
    assert (run.returncode, run.stdout) == (0, "-2147483648\n")


@needs_zig
def test_real_stdin_and_preprocessed_input(tmp_path: Path) -> None:
    proc = _shim(tmp_path, "-march=x86-64" if _is_x86_64() else "-mcpu=baseline", "-E", "-",
                 stdin="int x = __LINE__;\n")
    assert proc.returncode == 0, proc.stderr
    assert "int x = 1;" in proc.stdout
    (tmp_path / "p.i").write_text("int q(void) { return 1; }\n")
    proc = _shim(tmp_path, "-c", "p.i")
    assert proc.returncode == 0, proc.stderr


def _is_x86_64() -> bool:
    import platform

    return platform.machine().lower() in ("x86_64", "amd64")


@needs_zig
@pytest.mark.skipif(not _is_x86_64(), reason="checks x86-64 feature macros")
def test_real_default_cpu_is_baseline(tmp_path: Path) -> None:
    proc = _shim(tmp_path, "-dM", "-E", "-x", "c", "-")
    assert proc.returncode == 0, proc.stderr
    assert "__x86_64__" in proc.stdout
    assert "__AVX2__" not in proc.stdout


@needs_zig
@linux_only
def test_real_extension_with_this_pythons_own_flags(tmp_path: Path) -> None:
    # uv-managed Pythons link every extension with -Wl,--exclude-libs,ALL.
    def flags(name: str):
        return shlex.split(sysconfig.get_config_var(name) or "")

    (tmp_path / "ext.c").write_text(
        "#include <Python.h>\n"
        'static PyModuleDef def = {PyModuleDef_HEAD_INIT, "ext", NULL, -1, NULL};\n'
        "PyMODINIT_FUNC PyInit_ext(void) { return PyModule_Create(&def); }\n"
    )
    include = f"-I{sysconfig.get_paths()['include']}"
    compile_args = [*flags("CFLAGS"), *flags("CCSHARED"), include, "-c", "ext.c"]
    proc = _shim(tmp_path, *compile_args)
    assert proc.returncode == 0, proc.stderr
    out = "ext" + sysconfig.get_config_var("EXT_SUFFIX")
    # LDSHARED is "<compiler> <flags...>"; the shim stands in for the compiler.
    proc = _shim(tmp_path, *flags("LDSHARED")[1:], "ext.o", "-o", out)
    assert proc.returncode == 0, proc.stderr
    subprocess.run([sys.executable, "-c", "import ext"], cwd=tmp_path, check=True)


@needs_zig
def test_real_queries_still_work(tmp_path: Path) -> None:
    for argv in (["-dumpmachine"], ["--version"], ["-v"]):
        proc = _shim(tmp_path, *argv)
        assert proc.returncode == 0, (argv, proc.stderr)


@needs_zig
def test_real_failure_exit_code_is_passed_on(tmp_path: Path) -> None:
    (tmp_path / "bad.c").write_text("int main( {\n")
    assert _shim(tmp_path, "-c", "bad.c").returncode != 0


@needs_zig
def test_real_ar_and_ranlib(tmp_path: Path) -> None:
    (tmp_path / "a.c").write_text("int a(void) { return 1; }\n")
    assert _shim(tmp_path, "-c", "a.c", "-o", "a.o").returncode == 0
    assert _shim(tmp_path, "rcs", "liba.a", "a.o", tool="ar").returncode == 0
    proc = _shim(tmp_path, "liba.a", tool="ranlib")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "flag, expected",
    [
        ("-march=skylake-avx512", "-march=skylake_avx512"),
        ("-mcpu=cortex-a72", "-mcpu=cortex_a72"),
        ("-march=armv8-a", "-mcpu=baseline"),
        ("-march=armv8.2-a+crypto", "-march=armv8.2-a+crypto"),
        ("-march=native", "-march=native"),
    ],
)
def test_cpu_names_are_spelled_the_zig_way(flag: str, expected: str) -> None:
    args, warnings = zigcc.translate([flag, "-c", "a.c"], "cc")
    assert expected in args
    assert warnings == []


def test_package_metadata_note_is_dropped() -> None:
    args, warnings = zigcc.translate(['-Wl,--package-metadata={"a":1},-O1', "a.o"], "cc")
    assert not any("package-metadata" in a for a in args)
    assert warnings == []


def test_double_dash_target_takes_a_value() -> None:
    assert zigcc._links_openmp(["--target", "aarch64-linux-gnu", "-fopenmp"]) is False


def test_native_abi_resolves_to_the_hosts() -> None:
    assert zigcc.multiarch("x86_64-linux-native") in ("x86_64-linux-gnu", "x86_64-linux-musl")


@pytest.mark.parametrize("token", ["-IC:\\a b\\", "-IC:\\a b\\\\", '-DX="a b"', "-IC:\\ab\\"])
def test_rewritten_response_file_keeps_tokens_intact(token: str, tmp_path: Path) -> None:
    source = tmp_path / "args.rsp"
    source.write_text(f"-static-libgcc '{token}' -DY=1")
    argv, _, temps, _ = zigcc._translate_responses([f"@{source}"])
    try:
        assert zigcc._split_response(Path(argv[0][1:]).read_text()) == [token, "-DY=1"]
    finally:
        for path in temps:
            os.remove(path)


@pytest.mark.parametrize("query", ["-dumpmachine", "-print-search-dirs", "-v"])
def test_queries_get_a_target_without_glibc_version(query: str) -> None:
    args, _ = zigcc.translate([query], "cc", target="x86_64-linux-gnu.2.28")
    assert args[args.index("-target") + 1] == "x86_64-linux-gnu"


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/usr/lib64/libm.so", "-lm"),
        ("/lib/x86_64-linux-gnu/libpthread.so.0", "-lpthread"),
        ("/usr/lib64/libz.so", "/usr/lib64/libz.so"),
        ("/opt/x/lib/libm.a", "/opt/x/lib/libm.a"),
    ],
)
def test_host_glibc_libraries_are_not_linked_by_path(path: str, expected: str) -> None:
    args, _ = zigcc.translate(["a.o", path], "cc", target="x86_64-linux-gnu.2.28")
    assert expected in args
    # Without a pinned target the host's libraries are the right ones.
    assert path in zigcc.translate(["a.o", path], "cc")[0]


def test_werror_is_ignored_only_when_asked(monkeypatch) -> None:
    commands = []
    monkeypatch.setattr(zigcc, "find_zig", lambda: "zig")
    monkeypatch.setattr(zigcc, "_exec", lambda command, temps=(): commands.append(command) or 0)
    zigcc._compile("cc", ["-Werror", "-Wall", "-c", "a.c"])
    monkeypatch.setenv("ZYNG_CC_NO_WERROR", "1")
    zigcc._compile("cc", ["-Werror", "-Wall", "-c", "a.c"])
    assert ["-Werror" in command for command in commands] == [True, False]
