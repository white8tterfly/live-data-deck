"""开机自启动：在当前用户 Run 键登记启动命令。

绿色版登记 exe 自身，源码运行登记 pythonw/python + run.py；命令统一带 --no-browser
和 --no-startup-window，登录后只起服务、不弹浏览器或加载窗。仅在 Windows 生效，
其它平台所有函数安全空转。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "LiveDataDeck"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

if os.name == "nt":
    import winreg
else:
    winreg = None


def is_supported() -> bool:
    """当前平台能否登记开机自启动。"""
    return os.name == "nt"


def startup_command() -> str:
    """返回写入 Run 键的完整命令行。

    冻结运行时指向 exe；源码运行优先同目录的 pythonw.exe，避免登录时闪出控制台。
    路径一律加引号，兼容空格与中文目录。
    """
    if getattr(sys, "frozen", False):
        return (f'"{Path(sys.executable).resolve()}" --no-browser '
                "--no-startup-window")
    script = Path(__file__).resolve().parent.parent / "run.py"
    interp = Path(sys.executable).resolve()
    pythonw = interp.with_name("pythonw.exe")
    if pythonw.exists():
        interp = pythonw
    return (f'"{interp}" "{script}" --no-browser '
            "--no-startup-window")


def read_command() -> str | None:
    """读取已登记的启动命令；没有登记或读取失败时返回 None。"""
    if not is_supported() or winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                            0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
    except OSError:
        return None
    return str(value)


def set_enabled(on: bool) -> None:
    """写入或删除 Run 键值。

    写入失败（权限不足、注册表被策略锁定等）抛 OSError，由调用方转成用户可见错误；
    关闭时键或值不存在按成功处理。
    """
    if not is_supported() or winreg is None:
        return
    if on:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                            0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, APP_NAME)
    except FileNotFoundError:
        pass


def sync(enabled: bool) -> None:
    """按配置校正启动项。

    开启时确保值存在且指向当前路径，关闭时删除残留；每次启动都调用一次，
    程序目录整体移动后无需用户重新保存设置。
    """
    if not is_supported():
        return
    if enabled:
        if read_command() != startup_command():
            set_enabled(True)
    elif read_command() is not None:
        set_enabled(False)
