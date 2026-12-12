#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动入口：起本地 Web 服务，就绪后自动打开浏览器。

--host 监听地址（默认 127.0.0.1，仅本机可达）、--port 端口（默认 8787）、
--no-browser 不自动开浏览器。绿色版无控制台打包，双击时显示原生启动窗；
网页重启、升级和开机自启传 --no-startup-window，避免重复弹窗。
窗口关闭、网页退出和托盘退出都走 uvicorn 的 should_exit，不做硬杀。
"""
from __future__ import annotations

import argparse
import atexit
import ctypes
import os
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import uvicorn
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from recorder import __version__ as app_version
from recorder import autostart
from recorder.config import SETTINGS_FILE
from recorder.startup import (StartupLog, StartupWindow,
                              apply_console_brand_icon,
                              configure_taskbar_identity,
                              format_startup_failure)
from server.app import create_app


def _process_image_path(pid: int) -> str:
    """取某个进程的可执行文件完整路径；拿不到（权限不足等）返回空串。"""
    k32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        k32.CloseHandle(handle)


def _parent_process_id(pid: int) -> int:
    """用 NtQueryInformationProcess 取父 PID；取不到返回 0。"""
    if os.name != "nt":
        return 0

    class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [("reserved1", ctypes.c_void_p),
                    ("peb_base", ctypes.c_void_p),
                    ("reserved2", ctypes.c_void_p * 2),
                    ("unique_process", ctypes.c_void_p),
                    ("parent_process", ctypes.c_void_p)]

    ntdll = ctypes.windll.ntdll
    k32 = ctypes.windll.kernel32
    handle = _process_handle(pid)
    if not handle:
        return 0
    try:
        ntdll.NtQueryInformationProcess.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        info = _PROCESS_BASIC_INFORMATION()
        length = ctypes.c_ulong()
        status = ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(info), ctypes.sizeof(info),
            ctypes.byref(length))
        if status != 0:
            return 0
        return int(info.parent_process or 0)
    finally:
        k32.CloseHandle(handle)


def _process_handle(pid: int):
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    return k32.OpenProcess(0x1000, False, pid)


def _launch_context() -> str:
    """区分资源管理器双击、终端启动和其它自动拉起方式。

    onedir 引导进程可能再套一层同名 exe，所以最多向上找四层；只有最近的
    外部父进程是 explorer 才视为双击，无法确认时按自动启动处理，避免弹窗。
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return "other"
    terminal_names = {
        "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe",
        "conhost.exe", "code.exe", "trae.exe", "trae cn.exe",
        "devenv.exe", "idea64.exe", "python.exe", "pythonw.exe",
    }
    own_name = Path(sys.executable).name.lower()
    pid = os.getpid()
    seen = set()
    for _ in range(4):
        ppid = _parent_process_id(pid)
        if not ppid or ppid in seen:
            return "other"
        seen.add(ppid)
        path = _process_image_path(ppid)
        if not path:
            return "other"
        name = Path(path).name.lower()
        if name == own_name or name == "python.exe":
            pid = ppid
            continue
        if name == "explorer.exe":
            return "explorer"
        if name in terminal_names:
            return "terminal"
        return "other"
    return "other"


def _attach_parent_console() -> bool:
    """GUI 子系统 exe 从终端启动时挂回父控制台，让日志仍有地方显示。"""
    if os.name != "nt":
        return False
    if ctypes.windll.kernel32.GetConsoleWindow():
        return True
    try:
        return bool(ctypes.windll.kernel32.AttachConsole(0xFFFFFFFF))
    except Exception:
        return False


def _enable_dpi_awareness() -> None:
    """让进程按系统缩放在原生分辨率下绘制 Win32 界面。

    绿色版 exe 没有 DPI 清单，125% / 150% 缩放下通知区域菜单会被系统位图拉伸，
    文字发虚、边缘被裁。必须在进程创建任何窗口之前调用，所以放在 main() 第一行；
    逐级回退：Win10 1703+ 的 Per-Monitor V2 → Win8.1 的 Per-Monitor → Vista 的
    System 感知。哪一级都失败就静默跳过——菜单还能用，只是可能发虚，不能因此拖垮服务启动。
    """
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 是 -4 的伪句柄，不是指针
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:   # PROCESS_PER_MONITOR_DPI_AWARE
            return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


# 通知区域图标（仅绿色版）
# ctypes 的 Windows 专用类型只在该系统上存在，收在条件里定义，保证本文件在 macOS / Linux 下照旧可导入
if os.name == "nt":
    _WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p,
                                  ctypes.c_uint, ctypes.c_size_t,
                                  ctypes.c_ssize_t)

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _MSG(ctypes.Structure):
        """GetMessageW 倒出来的消息结构，字段顺序与布局必须和 Win32 对齐。"""
        _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                    ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t),
                    ("time", ctypes.c_ulong), ("pt", _POINT)]

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", ctypes.c_uint), ("lpfnWndProc", _WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                    ("hCursor", ctypes.c_void_p),
                    ("hbrBackground", ctypes.c_void_p),
                    ("lpszMenuName", ctypes.c_wchar_p),
                    ("lpszClassName", ctypes.c_wchar_p)]

    class _NOTIFYICONDATAW(ctypes.Structure):
        """托盘图标描述结构；用 Vista 之前的字段集，cbSize 传本结构自身大小即可。"""
        _fields_ = [("cbSize", ctypes.c_ulong), ("hWnd", ctypes.c_void_p),
                    ("uID", ctypes.c_uint), ("uFlags", ctypes.c_uint),
                    ("uCallbackMessage", ctypes.c_uint),
                    ("hIcon", ctypes.c_void_p),
                    ("szTip", ctypes.c_wchar * 128),
                    ("dwState", ctypes.c_ulong),
                    ("dwStateMask", ctypes.c_ulong),
                    ("szInfo", ctypes.c_wchar * 256),
                    ("uTimeoutOrVersion", ctypes.c_uint),
                    ("szInfoTitle", ctypes.c_wchar * 64),
                    ("dwInfoFlags", ctypes.c_ulong)]


_TRAY_CLASS_NAME = "LiveDataDeckTray"
_TRAY_CALLBACK_MSG = 0x8000 + 1         # WM_APP + 1，托盘回调发给隐藏窗口的消息
_TRAY_UID = 1
_TRAY_MENU_OPEN = 1
_TRAY_MENU_QUIT = 2

# 托盘线程与主线程共享的状态：句柄、图标描述、菜单动作与窗口过程（过程引用要一直留着，否则会被回收）
_tray = {"hwnd": None, "nid": None, "added": False,
         "open_url": "", "on_quit": None, "wndproc": None}


def _remove_tray_icon() -> None:
    """摘掉通知区域图标；没建过或已经摘过就什么都不做。"""
    nid = _tray["nid"]
    if nid is None or not _tray["added"]:
        return
    try:
        ctypes.windll.shell32.Shell_NotifyIconW(2, ctypes.byref(nid))   # NIM_DELETE
    except Exception:
        pass
    _tray["added"] = False


def _load_tray_icon(hinst):
    """取通知区域用的图标：优先 exe 自带的品牌图标，实在没有才退回系统默认。

    按 SM_CXSMICON 加载小图标资源，任务栏 16px 直接用 16px 那一档，
    不像 LoadIcon 那样取 32px 让系统缩小、边缘发糊。
    """
    user32 = ctypes.windll.user32
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadIconW.restype = ctypes.c_void_p
    cx = user32.GetSystemMetrics(49)                        # SM_CXSMICON
    cy = user32.GetSystemMetrics(50)                        # SM_CYSMICON
    hicon = user32.LoadImageW(hinst, ctypes.c_void_p(1), 1,  # 1 = IMAGE_ICON，ID 1 为 exe 主图标
                              cx, cy, 0)
    if not hicon:
        hicon = user32.LoadImageW(hinst, ctypes.c_void_p(1), 1, 0, 0, 0x40)  # LR_DEFAULTSIZE
    if not hicon:
        hicon = user32.LoadIconW(None, ctypes.c_void_p(32512))               # IDI_APPLICATION
    return hicon


def _show_tray_menu(hwnd) -> None:
    """弹出托盘右键菜单。

    用 TPM_RETURNCMD 直接把选中项取回来，省掉把 WM_COMMAND 转发一遍的麻烦；
    右对齐 + 底对齐让菜单从光标左上方展开，再叠加 TPM_WORKAREA 限制在屏幕工作区内，
    任务栏贴着屏幕底边时菜单也不会被推出屏幕或被任务栏盖住。
    弹之前先抢前台窗口，否则点菜单外面菜单不会自动收起（Windows 的老规矩）。
    """
    user32 = ctypes.windll.user32
    menu = ctypes.c_void_p(user32.CreatePopupMenu())
    if not menu:
        return
    user32.AppendMenuW(menu, 0, _TRAY_MENU_OPEN, "打开界面")
    user32.AppendMenuW(menu, 0, _TRAY_MENU_QUIT, "退出")
    pt = _POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    user32.SetForegroundWindow(hwnd)
    # RIGHTBUTTON | RETURNCMD | RIGHTALIGN | BOTTOMALIGN | WORKAREA
    flags = 0x0002 | 0x0100 | 0x0008 | 0x0020 | 0x10000
    cmd = user32.TrackPopupMenuEx(menu, flags, pt.x, pt.y, hwnd, None)
    user32.PostMessageW(hwnd, 0, 0, 0)
    user32.DestroyMenu(menu)
    if cmd == _TRAY_MENU_OPEN and _tray["open_url"]:
        webbrowser.open(_tray["open_url"])
    elif cmd == _TRAY_MENU_QUIT and _tray["on_quit"]:
        _tray["on_quit"]()


def _tray_wnd_proc(hwnd, msg, wparam, lparam):
    """隐藏窗口的窗口过程：只认托盘回调消息与窗口销毁，其余交回系统默认处理。"""
    if msg == _TRAY_CALLBACK_MSG:
        if lparam in (0x0202, 0x0205):                      # 左键 / 右键弹起
            _show_tray_menu(hwnd)
    elif msg == 0x0002:                                     # WM_DESTROY
        ctypes.windll.user32.PostQuitMessage(0)
    return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _tray_loop(open_url: str, on_quit) -> None:
    """托盘线程主体：注册窗口类、建隐藏窗口、挂图标，然后跑消息循环。

    全程包在 try 里：托盘建不起来（系统限制、资源不足）顶多是没图标，
    不能把服务启动带崩。
    """
    try:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        # 句柄用 c_void_p 承接：默认返回类型是 c_int，会把 64 位句柄截断，再传回去就错了
        user32.LoadIconW.restype = ctypes.c_void_p
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.CreatePopupMenu.restype = ctypes.c_void_p
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        # 必须声明参数类型：lParam 里有指针值，按默认 c_int 传会溢出报错，
        # 消息处理直接返回 0，菜单消息也跟着一起坏掉
        user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                          ctypes.c_size_t, ctypes.c_ssize_t]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p

        _tray["open_url"] = open_url
        _tray["on_quit"] = on_quit
        _tray["wndproc"] = _WNDPROC(_tray_wnd_proc)

        hinst = ctypes.c_void_p(kernel32.GetModuleHandleW(None))
        wc = _WNDCLASSW()
        wc.lpfnWndProc = _tray["wndproc"]
        wc.hInstance = hinst
        wc.lpszClassName = _TRAY_CLASS_NAME
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = ctypes.c_void_p(user32.CreateWindowExW(
            0, _TRAY_CLASS_NAME, "LiveDataDeck", 0,
            0, 0, 0, 0, None, None, hinst, None))
        if not hwnd:
            return
        _tray["hwnd"] = hwnd

        hicon = _load_tray_icon(hinst)
        if not hicon:
            return

        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = _TRAY_UID
        nid.uFlags = 0x1 | 0x2 | 0x4                        # MESSAGE | ICON | TIP
        nid.uCallbackMessage = _TRAY_CALLBACK_MSG
        nid.hIcon = hicon
        nid.szTip = "直播数据舱 · 录制中"
        if not shell32.Shell_NotifyIconW(0, ctypes.byref(nid)):         # NIM_ADD
            return
        _tray["nid"] = nid
        _tray["added"] = True

        msg = _MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception:
        return


def _start_tray(open_url: str, on_quit) -> None:
    """冻结运行时挂托盘；源码运行保留终端，不必重复占用通知区域。"""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    threading.Thread(target=_tray_loop, args=(open_url, on_quit),
                     daemon=True).start()


def _register_shutdown_route(app, endpoint) -> None:
    """把停机接口挂到静态资源兜底路由之前。

    create_app 末尾用 app.mount("/", StaticFiles(...)) 兜底，Starlette 按注册顺序逐条匹配，
    直接 add_api_route 会排在兜底之后、永远轮不到，所以取那个 Mount 的下标插到它前面。
    """
    routes = app.router.routes
    index = next((i for i, r in enumerate(routes) if isinstance(r, Mount)),
                 len(routes))
    routes.insert(index, Route("/api/shutdown", endpoint, methods=["POST"]))


def _program_prefix() -> list[str]:
    """重启后的程序入口；源码运行保留当前入口脚本，绿色版直接启动 exe。"""
    if getattr(sys, "frozen", False):
        return [str(sys.executable)]
    entry = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else None
    if entry is None or not entry.is_file():
        entry = Path(__file__).resolve()
    return [str(sys.executable), str(entry)]


def _restart_command(pid: int, host: str, port: int) -> list[str]:
    args = _program_prefix()
    args.extend(["--restart-helper", str(pid),
                 "--host", host, "--port", str(port),
                 "--no-startup-window"])
    return args


def _spawn_restart_helper(pid: int, host: str, port: int) -> None:
    """启动活过旧进程的守护进程；禁止脱离作业时退回普通隐藏子进程。"""
    command = _restart_command(pid, host, port)
    cwd = os.getcwd()
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    attempts = [no_window | 0x01000000, no_window] if os.name == "nt" else [0]
    last_error: OSError | None = None
    for flags in attempts:
        try:
            kwargs = {"start_new_session": True} if os.name != "nt" else {}
            subprocess.Popen(command, cwd=cwd, close_fds=True,
                             creationflags=flags, **kwargs)
            return
        except OSError as e:
            last_error = e
    raise RuntimeError(f"无法启动重启辅助进程：{last_error}") from last_error


def _request_service_restart(pid: int, host: str, port: int,
                             request_shutdown, update_command=None) -> None:
    """重启请求成功后再优雅停机；请求失败时保留当前进程，交给接口报告错误。"""
    if autostart.restart_mode() == "systemd" and update_command is None:
        # --no-block 让 systemctl 在停止当前 cgroup 前返回，避免客户端自己被 SIGTERM 打断。
        if not autostart.request_restart():
            raise OSError("systemd 重启请求未执行")
    elif update_command is not None:
        _spawn_detached_command(update_command)
    else:
        _spawn_restart_helper(pid, host, port)
    request_shutdown()


def _spawn_detached_command(command: list[str]) -> None:
    """启动独立更新助手；Linux 使用新会话，Windows 沿用隐藏且可脱离作业的标志。"""
    cwd = os.getcwd()
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    attempts = [no_window | 0x01000000, no_window] if os.name == "nt" else [0]
    last_error: OSError | None = None
    for flags in attempts:
        try:
            command_cwd = cwd
            if command[1:3] == ["-m", "recorder.linux_update"] and "--install-dir" in command:
                command_cwd = command[command.index("--install-dir") + 1]
            kwargs = {"start_new_session": True} if os.name != "nt" else {}
            subprocess.Popen(command, cwd=command_cwd, close_fds=True,
                             creationflags=flags, **kwargs)
            return
        except OSError as e:
            last_error = e
    raise RuntimeError(f"无法启动升级辅助进程：{last_error}") from last_error


def _wait_for_process_exit(pid: int, timeout: float = 3600.0) -> bool:
    """等待旧 PID 退出；已经不存在可以继续，超时或无权访问则取消重启。"""
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.WaitForSingleObject.restype = ctypes.c_uint32
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_bool
        handle = k32.OpenProcess(0x00100000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87
        try:
            return k32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            k32.CloseHandle(handle)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.5)
    return False


def _run_restart_helper(pid: int, host: str, port: int) -> int:
    """等旧服务退出后，以原工作目录启动新实例，且不再自动打开浏览器。"""
    if not _wait_for_process_exit(pid):
        print(f"重启取消：等待进程 {pid} 退出超时或无权访问", file=sys.stderr)
        return 1
    command = _program_prefix()
    command.extend(["--host", host, "--port", str(port), "--no-browser",
                    "--no-startup-window"])
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs = {"start_new_session": True} if os.name != "nt" else {}
        subprocess.Popen(command, cwd=os.getcwd(), close_fds=True,
                         creationflags=flags if os.name == "nt" else 0,
                         **kwargs)
        return 0
    except OSError as e:
        print(f"重启失败：无法启动 {command!r}：{e}", file=sys.stderr)
        return 1


def _start_browser_when_ready(server: uvicorn.Server, url: str,
                              startup: StartupWindow,
                              should_open: bool) -> None:
    """等 uvicorn 完成端口绑定与 lifespan 后再开浏览器。

    轮询期间同时观察启动窗取消与进程退出；端口占用会让 uvicorn 直接 SystemExit，
    这里不能把它误判为成功。
    """
    wait_started = time.monotonic()
    warned_slow = False
    while True:
        if server.should_exit or startup.cancelled.is_set():
            return
        if server.started:
            startup.set_stage("服务已就绪", "正在打开直播数据舱")
            if should_open:
                try:
                    webbrowser.open(url)
                except Exception as exc:
                    print(f"打开浏览器失败：{exc}", flush=True)
            startup.ready()
            return
        if not warned_slow and time.monotonic() - wait_started > 30:
            startup.set_stage("仍在等待服务就绪",
                              "正在完成录制管理器初始化，请稍候")
            warned_slow = True
        time.sleep(0.1)


def _run_server(args, log: StartupLog, startup: StartupWindow) -> int:
    """组装并运行服务；启动异常统一转成可读错误窗与完整日志。"""
    server: uvicorn.Server | None = None
    tray_started = False
    shutdown_requested = False

    def request_shutdown() -> None:
        nonlocal shutdown_requested
        shutdown_requested = True
        _remove_tray_icon()
        if server is not None:
            threading.Timer(
                0.4, lambda: setattr(server, "should_exit", True)).start()

    startup.on_cancel = request_shutdown
    try:
        startup.set_stage("正在加载配置与录制任务", "读取设置、房间列表和静态资源")
        app = create_app(access_host=args.host)
        app.state.listen_port = args.port
        if startup.cancelled.is_set():
            return 0
        startup.set_stage("正在启动本地服务", f"监听 {args.host}:{args.port}")
        server = uvicorn.Server(uvicorn.Config(
            app, host=args.host, port=args.port, log_level="warning"))
        if startup.cancelled.is_set():
            return 0

        async def shutdown_endpoint(_request):
            """网页侧栏「退出服务」按钮打过来的停机请求。"""
            request_shutdown()
            return JSONResponse({"ok": True})

        def request_restart(update_command=None) -> None:
            """准备好重启 / 升级路径后，走与退出相同的优雅停机。"""
            _request_service_restart(
                os.getpid(), args.host, args.port, request_shutdown,
                update_command=update_command)

        _register_shutdown_route(app, shutdown_endpoint)
        app.state.request_shutdown = request_shutdown
        app.state.request_restart = request_restart

        _start_tray(args.url, request_shutdown)
        tray_started = True
        threading.Thread(
            target=_start_browser_when_ready,
            args=(server, args.url, startup, not args.no_browser),
            daemon=True).start()
        print(f"录制器启动：{args.url}", flush=True)
        server.run()
        if startup.cancelled.is_set() or shutdown_requested:
            return 0
        if not server.started:
            raise RuntimeError("服务在就绪前停止，完整原因见启动日志")
        return 0
    except SystemExit as exc:
        if startup.cancelled.is_set():
            return 0
        return _show_startup_error(exc, args.url, log, startup)
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            return 0
        if startup.cancelled.is_set():
            return 0
        return _show_startup_error(exc, args.url, log, startup)
    finally:
        if tray_started:
            _remove_tray_icon()
        startup.close()


def _show_startup_error(exc: BaseException, url: str, log: StartupLog,
                        startup: StartupWindow) -> int:
    detail = "".join(traceback.format_exception(
        type(exc), exc, exc.__traceback__))
    recent = log.recent()
    if recent:
        detail += "\n--- 最近启动日志 ---\n" + recent
    log.write_failure(detail)
    summary = format_startup_failure(exc, url, log.recent())
    print(detail, file=sys.stderr, flush=True)
    if startup.available:
        startup.show_error(summary, log.dir)
        startup.wait_closed()
    else:
        print("\n" + summary, file=sys.stderr, flush=True)
        # 显式静默的重启 / 自启不弹框；无法识别来源的冻结实例失败时仍给出提示。
        frozen = bool(getattr(sys, "frozen", False))
        unexpected_auto = (frozen
                           and not getattr(startup, "explicit_silent", False)
                           and not getattr(startup, "terminal_context", False))
        if getattr(startup, "enabled", False) or unexpected_auto:
            _show_native_startup_error(summary, log.dir)
    return 1


def _show_native_startup_error(summary: str, log_dir: Path) -> None:
    """自绘窗口创建失败时的最后兜底；源码终端启动不会走到这里。"""
    try:
        ctypes.windll.user32.MessageBoxW(
            None, summary + f"\n\n日志目录：{log_dir}",
            "直播数据舱启动失败", 0x10 | 0x1000)
    except Exception:
        pass


def main() -> int | None:
    # 必须在任何窗口创建之前设置，托盘和加载窗才会按原生分辨率绘制
    _enable_dpi_awareness()
    configure_taskbar_identity()
    apply_console_brand_icon()

    context = _launch_context()
    console_attached = context == "terminal" and _attach_parent_console()

    log = StartupLog()
    log.install_standard_streams(console_attached=console_attached)
    atexit.register(log.close)

    parser = argparse.ArgumentParser(description="B站直播弹幕录制器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-browser", action="store_true", dest="no_browser")
    parser.add_argument("--startup-window", dest="startup_window",
                        action="store_true", default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument("--no-startup-window", dest="startup_window",
                        action="store_false", help=argparse.SUPPRESS)
    parser.add_argument("--restart-helper", type=int, default=0,
                        help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.restart_helper:
        raise SystemExit(_run_restart_helper(
            args.restart_helper, args.host, args.port))

    if sys.platform.startswith("linux"):
        # 当前进程已经导入旧模块，应用成功后必须重新执行入口；事务只消费一次，
        # 失败时由 linux_update 恢复旧文件，这里继续启动当前版本。
        try:
            from recorder import linux_update
            result = linux_update.apply_pending(Path(__file__).resolve().parent)
        except linux_update.UpdateRollbackError as exc:
            # 混合版本可能无法继续安全录制；保留备份并停止，交给 systemd 退避重试，
            # 但事务已是 rollback_required，后续启动不会重复复制或删除现场。
            print(f"更新回滚失败，停止启动以避免运行混合版本：{exc}",
                  file=sys.stderr, flush=True)
            return 78
        except Exception as exc:
            print(f"启动前应用更新事务失败，继续使用当前版本：{exc}",
                  file=sys.stderr, flush=True)
            result = None
        if result is not None and result.get("state") == "applied":
            entry = Path(__file__).resolve()
            os.execv(sys.executable, [sys.executable, str(entry), *sys.argv[1:]])

    args.url = f"http://{args.host}:{args.port}/"
    os.environ["LDD_BIND_HOST"] = args.host
    os.environ["LDD_BIND_PORT"] = str(args.port)
    explicit_silent = args.startup_window is False
    if args.startup_window is None:
        args.startup_window = context == "explorer"
    ui_font = ""
    try:
        import json

        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("ui_font"), str):
            ui_font = raw["ui_font"]
    except (OSError, ValueError, TypeError):
        pass
    startup = StartupWindow(app_version, args.url, log.dir,
                            enabled=args.startup_window, font_value=ui_font)
    startup.explicit_silent = explicit_silent
    startup.terminal_context = context == "terminal"
    if args.startup_window and not startup.available:
        print("启动窗创建失败，继续在后台启动服务；错误可查看启动日志。",
              flush=True)
        if startup.error:
            log.write_failure("启动窗创建失败：\n" + startup.error)
    raise SystemExit(_run_server(args, log, startup))


if __name__ == "__main__":
    raise SystemExit(main())
