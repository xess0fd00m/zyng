"""Unit tests for the zig compiler env contract (zang.builder.zig_env)."""

from __future__ import annotations

from pathlib import Path

from zang import builder
from zang.project import Project


def test_default_env_contract(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    env = builder.zig_env()
    assert env["CC"] == "python -m ziglang cc"
    assert env["CXX"] == "python -m ziglang c++"
    assert env["LDSHARED"] == "python -m ziglang cc -shared"
    assert env["LDCXXSHARED"] == "python -m ziglang c++ -shared"
    assert env["AR"] == "python -m ziglang ar"
    assert env["ARFLAGS"] == "rcs"
    assert env["CFLAGS"] == "-O2"
    # exactly these keys, nothing else
    assert set(env) == {
        "CC",
        "CXX",
        "LDSHARED",
        "LDCXXSHARED",
        "AR",
        "ARFLAGS",
        "CFLAGS",
    }


def test_release_sets_o3(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    env = builder.zig_env(release=True)
    assert env["CFLAGS"] == "-O3"


def test_debug_sets_o2(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    assert builder.zig_env(release=False)["CFLAGS"] == "-O2"


def test_target_appended_on_cross(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    env = builder.zig_env(target="aarch64-linux-gnu")
    assert env["CC"] == "python -m ziglang cc -target aarch64-linux-gnu"
    assert env["CXX"] == "python -m ziglang c++ -target aarch64-linux-gnu"
    assert env["LDSHARED"] == "python -m ziglang cc -shared -target aarch64-linux-gnu"
    assert env["LDCXXSHARED"] == "python -m ziglang c++ -shared -target aarch64-linux-gnu"
    # AR is not retargeted
    assert env["AR"] == "python -m ziglang ar"


def test_no_target_no_target_flag(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    env = builder.zig_env()
    assert "-target" not in env["CC"]
    assert "-target" not in env["LDSHARED"]
    assert "-target" not in env["LDCXXSHARED"]


def test_macos_branch_adds_dynamic_lookup(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "darwin")
    env = builder.zig_env()
    assert env["LDSHARED"].endswith("-undefined dynamic_lookup")
    assert env["LDCXXSHARED"].endswith("-undefined dynamic_lookup")
    assert "-shared" in env["LDSHARED"]
    assert "-shared" in env["LDCXXSHARED"]
    # CC / CXX are not given the macOS linker flag
    assert "dynamic_lookup" not in env["CC"]
    assert "dynamic_lookup" not in env["CXX"]


def test_macos_branch_with_target(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "darwin")
    env = builder.zig_env(target="aarch64-macos")
    # both the cross target and the macOS lazy-lookup flags appear
    assert "-target aarch64-macos" in env["LDSHARED"]
    assert "-target aarch64-macos" in env["LDCXXSHARED"]
    assert env["LDSHARED"].endswith("-undefined dynamic_lookup")
    assert env["LDCXXSHARED"].endswith("-undefined dynamic_lookup")


def test_non_macos_has_no_dynamic_lookup(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    assert "dynamic_lookup" not in builder.zig_env()["LDSHARED"]
    assert "dynamic_lookup" not in builder.zig_env()["LDCXXSHARED"]


def test_compile_env_vendored_uses_bare_python(monkeypatch) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    project = Project(
        root=Path("/tmp/demo"), package="demo", modules=["_core"], vendor_zig=True
    )
    assert builder.compile_env(project, release=True, target="aarch64-linux-gnu") == (
        builder.zig_env(release=True, target="aarch64-linux-gnu", python="python")
    )


def test_ziglang_python_vendored_is_bare_python() -> None:
    assert builder.ziglang_python(vendor_zig=True) == "python"


def test_ziglang_python_shared_resolves_existing_env(monkeypatch, tmp_path) -> None:
    tool_root = tmp_path / "tools"
    bin_dir = "Scripts" if builder.sys.platform == "win32" else "bin"
    exe = "python.exe" if builder.sys.platform == "win32" else "python"
    python_path = tool_root / "ziglang" / bin_dir / exe
    python_path.parent.mkdir(parents=True)
    python_path.touch()

    monkeypatch.setattr(builder.uvtool, "tool_dir", lambda: tool_root)
    installed = []
    monkeypatch.setattr(builder.uvtool, "tool_install", lambda spec: installed.append(spec))

    result = builder.ziglang_python(vendor_zig=False)

    assert "\\" not in result
    assert result == str(python_path).replace("\\", "/")
    assert installed == []  # already present -- no install triggered


def test_ziglang_python_shared_installs_when_missing(monkeypatch, tmp_path) -> None:
    tool_root = tmp_path / "tools"  # ziglang/ subdir deliberately absent

    monkeypatch.setattr(builder.uvtool, "tool_dir", lambda: tool_root)
    installed = []
    monkeypatch.setattr(builder.uvtool, "tool_install", lambda spec: installed.append(spec))

    builder.ziglang_python(vendor_zig=False)

    assert installed == [builder.ZIGLANG_SPEC]


def test_compile_env_shared_uses_resolved_python(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(builder.sys, "platform", "linux")
    monkeypatch.setattr(builder, "ziglang_python", lambda vendor_zig: "/opt/zig/bin/python")
    project = Project(
        root=Path("/tmp/demo"), package="demo", modules=["_core"], vendor_zig=False
    )
    env = builder.compile_env(project)
    assert env["CC"] == "/opt/zig/bin/python -m ziglang cc"
