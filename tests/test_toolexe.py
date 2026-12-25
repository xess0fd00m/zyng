"""Unit tests for zyng.toolexe.resolve()."""

from __future__ import annotations

import sys
from pathlib import Path

from zyng import toolexe


def test_resolve_finds_sibling_of_current_interpreter(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    fake_python = tmp_path / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.touch()
    (tmp_path / "bin" / "conan").touch()
    monkeypatch.setattr(sys, "executable", str(fake_python))

    assert toolexe.resolve("conan") == str(tmp_path / "bin" / "conan")


def test_resolve_falls_back_to_bare_name_when_no_sibling(monkeypatch, tmp_path: Path) -> None:
    fake_python = tmp_path / "bin" / "python"
    fake_python.parent.mkdir(parents=True)
    fake_python.touch()
    monkeypatch.setattr(sys, "executable", str(fake_python))

    assert toolexe.resolve("conan") == "conan"


def test_resolve_uses_exe_suffix_on_windows(monkeypatch, tmp_path: Path) -> None:
    fake_python = tmp_path / "python.exe"
    fake_python.touch()
    (tmp_path / "conan.exe").touch()
    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setattr(sys, "platform", "win32")

    assert toolexe.resolve("conan") == str(tmp_path / "conan.exe")
