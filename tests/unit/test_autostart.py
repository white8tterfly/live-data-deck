"""开机自启动模块单元测试：命令拼装、平台判断与同步逻辑。

只测纯逻辑，不碰真实注册表：所有读写注册表的分支都在用例里替换成替身。
"""
from __future__ import annotations

from pathlib import Path

from recorder import autostart


def test_supported_follows_os_name(monkeypatch):
    """Windows 判定为支持，其它平台不支持。"""
    monkeypatch.setattr(autostart.os, "name", "nt")
    assert autostart.is_supported() is True
    monkeypatch.setattr(autostart.os, "name", "posix")
    assert autostart.is_supported() is False


def test_startup_command_frozen(monkeypatch, tmp_path):
    """冻结运行时命令指向 exe 本身，路径加引号并带 --no-browser。"""
    exe = tmp_path / "Live Data Deck.exe"
    exe.write_text("")
    monkeypatch.setattr(autostart.sys, "frozen", True, raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(exe))
    cmd = autostart.startup_command()
    assert cmd == (f'"{exe.resolve()}" --no-browser '
                   "--no-startup-window")


def test_startup_command_source_prefers_pythonw(monkeypatch, tmp_path):
    """源码运行优先 pythonw.exe，命令包含 run.py 与 --no-browser。"""
    interp = tmp_path / "python.exe"
    pythonw = tmp_path / "pythonw.exe"
    interp.write_text("")
    pythonw.write_text("")
    monkeypatch.delattr(autostart.sys, "frozen", raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(interp))
    cmd = autostart.startup_command()
    assert cmd.startswith(f'"{pythonw.resolve()}" ')
    assert cmd.endswith('run.py" --no-browser --no-startup-window')


def test_startup_command_source_falls_back(monkeypatch, tmp_path):
    """没有 pythonw.exe 时回退当前解释器。"""
    interp = tmp_path / "python.exe"
    interp.write_text("")
    monkeypatch.delattr(autostart.sys, "frozen", raising=False)
    monkeypatch.setattr(autostart.sys, "executable", str(interp))
    cmd = autostart.startup_command()
    assert cmd.startswith(f'"{interp.resolve()}" ')


def test_non_windows_noop(monkeypatch):
    """非 Windows 下同步与写入都安全空转。"""
    monkeypatch.setattr(autostart, "is_supported", lambda: False)
    calls = []
    original = autostart.set_enabled
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on))
    autostart.sync(True)
    autostart.sync(False)
    assert calls == []
    monkeypatch.setattr(autostart, "set_enabled", original)
    autostart.set_enabled(True)   # 真实函数按平台判断后直接返回，不抛错


def test_sync_enabled_rewrites_changed_path(monkeypatch):
    """开启状态下路径不一致时重写启动项。"""
    monkeypatch.setattr(autostart, "is_supported", lambda: True)
    monkeypatch.setattr(autostart, "startup_command", lambda: '"new" --no-browser')
    monkeypatch.setattr(autostart, "read_command", lambda: '"old" --no-browser')
    calls = []
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on))
    autostart.sync(True)
    assert calls == [True]


def test_sync_enabled_keeps_same_path(monkeypatch):
    """路径一致时不重复写注册表。"""
    monkeypatch.setattr(autostart, "is_supported", lambda: True)
    monkeypatch.setattr(autostart, "startup_command", lambda: '"same" --no-browser')
    monkeypatch.setattr(autostart, "read_command", lambda: '"same" --no-browser')
    calls = []
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on))
    autostart.sync(True)
    assert calls == []


def test_sync_disabled_removes_only_when_present(monkeypatch):
    """关闭时只在确有启动项的情况下删除。"""
    monkeypatch.setattr(autostart, "is_supported", lambda: True)
    state = {"value": "leftover"}
    calls = []
    monkeypatch.setattr(autostart, "read_command", lambda: state["value"])
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on))
    autostart.sync(False)
    assert calls == [False]
    state["value"] = None
    autostart.sync(False)
    assert calls == [False]
