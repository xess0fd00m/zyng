"""Unit tests for zyng.builder: what setup.py is told, and the wheel check."""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import List

import pytest

from zyng import builder
from zyng.project import Project


def _project(root: Path = Path("/tmp/demo"), vendor_zig: bool = True) -> Project:
    return Project(root=root, package="demo", vendor_zig=vendor_zig)


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(builder.sys, "platform", "linux")
    monkeypatch.setattr(
        builder.sysconfig, "get_config_var", lambda name: ".cpython-311-x86_64-linux-gnu.so"
    )
    monkeypatch.delenv("CFLAGS", raising=False)
    monkeypatch.delenv("CXXFLAGS", raising=False)


# --- build_env ---------------------------------------------------------------


def test_refuses_a_setup_py_that_would_use_the_system_compiler(tmp_path: Path) -> None:
    (tmp_path / "setup.py").write_text("from setuptools import setup\nsetup()\n")
    with pytest.raises(RuntimeError, match="older zyng"):
        builder.build_env(_project(tmp_path))


def test_vendored_debug_env_is_empty(linux) -> None:
    assert builder.build_env(_project()) == {}


def test_shared_env_points_at_the_zig_binary(linux, monkeypatch) -> None:
    monkeypatch.setattr(builder, "zig_binary", lambda: Path("/opt/ziglang/zig"))
    env = builder.build_env(_project(vendor_zig=False))
    assert env == {"ZYNG_ZIG": str(Path("/opt/ziglang/zig"))}


def test_release_keeps_the_users_cflags_last(linux, monkeypatch) -> None:
    assert builder.build_env(_project(), release=True) == {"CFLAGS": "-O3"}
    monkeypatch.setenv("CFLAGS", "-Og -g")
    assert builder.build_env(_project(), release=True) == {"CFLAGS": "-O3 -Og -g"}
    monkeypatch.setenv("CXXFLAGS", "-DX")
    assert builder.build_env(_project(), release=True)["CXXFLAGS"] == "-O3 -DX"


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_target_sets_the_architecture(linux, arch) -> None:
    env = builder.build_env(_project(), target=f"{arch}-linux-gnu")
    assert env == {"ZYNG_TARGET_ARCH": arch}


def test_musl_host_takes_musl_targets_only(linux, monkeypatch) -> None:
    monkeypatch.setattr(
        builder.sysconfig, "get_config_var", lambda name: ".cpython-311-x86_64-linux-musl.so"
    )
    env = builder.build_env(_project(), target="aarch64-linux-musl")
    assert env == {"ZYNG_TARGET_ARCH": "aarch64"}
    with pytest.raises(RuntimeError):
        builder.build_env(_project(), target="aarch64-linux-gnu")


@pytest.mark.parametrize(
    "target",
    ["x86_64-windows-gnu", "aarch64-macos", "riscv64-linux-gnu", "x86_64-linux-musl", "nonsense"],
)
def test_unsupported_targets_say_why(linux, target) -> None:
    with pytest.raises(RuntimeError, match="Windows and macOS wheels must be built on that OS"):
        builder.build_env(_project(), target=target)


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_no_cross_building_off_linux(monkeypatch, platform) -> None:
    monkeypatch.setattr(builder.sys, "platform", platform)
    with pytest.raises(RuntimeError, match="only supported on a Linux host"):
        builder.build_env(_project(), target="x86_64-linux-gnu")


# --- finding zig -------------------------------------------------------------


def _fake_tool_env(monkeypatch, tmp_path, create: bool) -> "tuple[Path, list]":
    bin_dir = "Scripts" if builder.sys.platform == "win32" else "bin"
    exe = "python.exe" if builder.sys.platform == "win32" else "python"
    python_path = tmp_path / "tools" / "ziglang" / bin_dir / exe
    if create:
        python_path.parent.mkdir(parents=True)
        python_path.touch()
    monkeypatch.setattr(builder.uvtool, "tool_dir", lambda: tmp_path / "tools")
    installed: List[str] = []
    monkeypatch.setattr(builder.uvtool, "tool_install", installed.append)
    return python_path, installed


def test_ziglang_python_vendored_is_bare_python() -> None:
    assert builder.ziglang_python(vendor_zig=True) == "python"


def test_ziglang_python_shared_resolves_existing_env(monkeypatch, tmp_path) -> None:
    python_path, installed = _fake_tool_env(monkeypatch, tmp_path, create=True)
    result = builder.ziglang_python(vendor_zig=False)
    assert "\\" not in result
    assert result == str(python_path).replace("\\", "/")
    assert installed == []  # already present -- no install triggered


def test_ziglang_python_shared_installs_when_missing(monkeypatch, tmp_path) -> None:
    _, installed = _fake_tool_env(monkeypatch, tmp_path, create=False)
    builder.ziglang_python(vendor_zig=False)
    assert installed == [builder.ZIGLANG_SPEC]


def test_zig_binary_asks_the_shared_python_where_ziglang_is(monkeypatch, tmp_path) -> None:
    python_path, installed = _fake_tool_env(monkeypatch, tmp_path, create=False)
    seen = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="/site/ziglang\n")

    monkeypatch.setattr(builder.uvtool, "_run", fake_run)
    monkeypatch.setattr(builder.sys, "platform", "linux")
    assert builder.zig_binary() == Path("/site/ziglang/zig")
    assert Path(seen[0][0]).parent.parent.name == "ziglang"
    assert installed == [builder.ZIGLANG_SPEC]


# --- the wheel check ---------------------------------------------------------

WHEEL = Path("demo-0.1.0-cp311-cp311-manylinux_2_28_x86_64.whl")


def _auditwheel_says(monkeypatch, report: dict) -> None:
    monkeypatch.setattr(
        builder.uvtool,
        "_run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=json.dumps(report)),
    )


@pytest.mark.parametrize("policy", ["manylinux_2_5_x86_64", "manylinux_2_28_x86_64"])
def test_audit_accepts_a_policy_at_least_as_compatible(monkeypatch, policy) -> None:
    _auditwheel_says(monkeypatch, {"overall_tag": policy})
    builder.audit_wheel(WHEEL)


@pytest.mark.parametrize(
    "policy",
    ["linux_x86_64", "manylinux_2_34_x86_64", "musllinux_1_2_x86_64", "manylinux_2_17_aarch64"],
)
def test_audit_rejects_anything_else(monkeypatch, policy) -> None:
    _auditwheel_says(monkeypatch, {"overall_tag": policy})
    with pytest.raises(RuntimeError, match=policy):
        builder.audit_wheel(WHEEL)


def test_audit_names_libraries_and_symbols(monkeypatch) -> None:
    _auditwheel_says(
        monkeypatch,
        {
            "overall_tag": "linux_x86_64",
            "external_libs": {"libfoo.so.1": None},
            "versioned_symbols": {"libc.so.6": ["GLIBC_2.2.5", "GLIBC_2.34", "GLIBC_PRIVATE"]},
            "policy_upgrades": {
                "manylinux_2_28_x86_64": {"blacklisted_symbols": {"libz.so.1": ["gzprintf"]}}
            },
        },
    )
    with pytest.raises(RuntimeError) as excinfo:
        builder.audit_wheel(WHEEL)
    message = str(excinfo.value)
    assert "libfoo.so.1" in message
    assert "GLIBC_2.34" in message and "GLIBC_2.2.5" not in message
    assert "gzprintf" in message


def test_audit_fails_when_auditwheel_cannot_tell(monkeypatch) -> None:
    _auditwheel_says(monkeypatch, {"error": "broken"})
    with pytest.raises(RuntimeError, match="could not check"):
        builder.audit_wheel(WHEEL)


def test_audit_skips_pure_wheels(monkeypatch) -> None:
    monkeypatch.setattr(builder.uvtool, "_run", lambda *a, **kw: pytest.fail("ran auditwheel"))
    builder.audit_wheel(Path("demo-0.1.0-py3-none-any.whl"))


def _shared_zig() -> "Path | None":
    """The shared zig binary if already installed; the test never installs it."""
    if builder.sys.platform != "linux" or not shutil.which("uv"):
        return None
    tools = Path(subprocess.check_output(["uv", "tool", "dir"], text=True).strip())
    return next(tools.glob("ziglang/lib/python*/site-packages/ziglang/zig"), None)


def test_audit_rejects_a_real_wheel_needing_a_newer_glibc(tmp_path) -> None:
    zig = _shared_zig()
    if zig is None or platform.machine() != "x86_64":
        pytest.skip("needs x86_64 Linux with the shared ziglang tool installed")
    (tmp_path / "m.c").write_text(
        "#include <pthread.h>\n"
        "int f(pthread_t *t, void *(*g)(void *)) { return pthread_create(t, 0, g, 0); }\n"
    )
    subprocess.run(
        [zig, "cc", "-target", "x86_64-linux-gnu.2.34", "-shared", "-fPIC", "m.c", "-o", "m.so"],
        cwd=tmp_path,
        check=True,
    )
    wheel = tmp_path / "demo-0.1.0-cp311-cp311-manylinux_2_28_x86_64.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.write(tmp_path / "m.so", "demo/m.cpython-311-x86_64-linux-gnu.so")
        info = "demo-0.1.0.dist-info/"
        archive.writestr(info + "METADATA", "Metadata-Version: 2.1\nName: demo\nVersion: 0.1.0\n")
        archive.writestr(
            info + "WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: cp311-cp311-manylinux_2_28_x86_64\n",
        )
        # auditwheel only looks at the files listed here.
        listed = ["demo/m.cpython-311-x86_64-linux-gnu.so", info + "METADATA", info + "WHEEL"]
        archive.writestr(info + "RECORD", "".join(f"{name},,\n" for name in [*listed, info + "RECORD"]))

    with pytest.raises(RuntimeError, match="GLIBC_2.34"):
        builder.audit_wheel(wheel)


# --- build_wheel -------------------------------------------------------------


@pytest.fixture
def fake_uv_build(linux, monkeypatch):
    calls: List[dict] = []

    def fake(cwd, env=None, python=None, out_dir=None):
        calls.append({"env": env, "python": python})
        out_dir.mkdir(parents=True)
        tag = f"cp{python.replace('.', '')}" if python else "cp311"
        (out_dir / f"demo-0.1.0-{tag}-{tag}-manylinux_2_28_x86_64.whl").write_bytes(b"w")
        (out_dir / "demo-0.1.0.tar.gz").write_bytes(b"s")

    monkeypatch.setattr(builder.uvtool, "build_dist", fake)
    monkeypatch.setattr(builder, "audit_wheel", lambda wheel: None)
    return calls


def test_build_wheel_builds_once_per_python(tmp_path, fake_uv_build) -> None:
    written = builder.build_wheel(_project(tmp_path), pythons=["3.11", "3.12"])
    assert [c["python"] for c in fake_uv_build] == ["3.11", "3.12"]
    assert fake_uv_build[0]["env"] == {"CFLAGS": "-O3"}
    assert sorted(p.name for p in written) == sorted(p.name for p in (tmp_path / "dist").iterdir())
    assert len(written) == 3  # two wheels, one sdist


def test_build_wheel_defaults_to_the_venv_python(tmp_path, fake_uv_build, monkeypatch) -> None:
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    seen = []
    monkeypatch.setattr(
        builder.uvtool, "build_dist", lambda cwd, env, python, out_dir: seen.append(python)
    )
    builder.build_wheel(_project(tmp_path), sdist=False)
    assert seen == [str(python)]


def test_build_wheel_writes_nothing_when_a_wheel_fails_the_check(
    tmp_path, fake_uv_build, monkeypatch
) -> None:
    def reject(wheel):
        raise RuntimeError("no")

    monkeypatch.setattr(builder, "audit_wheel", reject)
    with pytest.raises(RuntimeError):
        builder.build_wheel(_project(tmp_path))
    assert not (tmp_path / "dist").exists()
