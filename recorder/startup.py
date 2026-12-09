"""绿色版启动日志与 Windows 原生加载窗。

无控制台打包后，print、uvicorn 和第三方库仍可能写 sys.stdout / sys.stderr。
这里把这些输出接到 data/logs/startup.log，并在启动失败时保留独立错误日志。
加载窗只负责显示启动阶段和错误；是否停机由 run.py 的回调决定。
"""
from __future__ import annotations

import ctypes
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

_MAX_LOG_BYTES = 1_000_000
_REDACTIONS = (
    (re.compile(r"(?i)((?:SESSDATA|bili_jct|refresh_token|access_token|ticket)"
                r"\"?\s*[=:]\s*\"?)[^&\"'\s,;}]+"), r"\1***"),
    (re.compile(r"(?i)((?:llm(?:[_-]?api)?|api)[_-]?key\"?\s*[=:]\s*\"?)"
                r"[^&\s,;\"'}]+"), r"\1***"),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s;,\"']+"), r"\1***"),
    (re.compile(r"(?i)((?:set-cookie|cookie)\"?\s*:\s*\"?)[^\r\n]+"), r"\1***"),
)


def _redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _log_dir_candidates() -> list[Path]:
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent
    else:
        root = Path(__file__).resolve().parent.parent
    candidates = [root / "data" / "logs"]
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidates.append(Path(local) / "LiveDataDeck" / "logs")
    candidates.append(Path(tempfile.gettempdir()) / "LiveDataDeck" / "logs")
    return candidates


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > _MAX_LOG_BYTES:
            old = path.with_name(path.name + ".old")
            if old.exists():
                old.unlink()
            os.replace(path, old)
    except OSError:
        pass


class StartupLog:
    """启动期文本日志；同时保留最近若干行，供端口绑定失败时显示。"""

    def __init__(self, directory: Path | str | None = None) -> None:
        self._lock = threading.Lock()
        self._recent: deque[str] = deque(maxlen=80)
        self._file = None
        self.dir = Path(directory) if directory is not None else None
        candidates = [self.dir] if self.dir is not None else _log_dir_candidates()
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                path = candidate / "startup.log"
                _rotate_if_needed(path)
                self._file = open(path, "a", encoding="utf-8", errors="replace")
                self.dir = candidate
                break
            except OSError:
                continue
        if self.dir is None:
            self.dir = Path(tempfile.gettempdir())

    def write(self, text: str) -> None:
        if not text:
            return
        text = _redact(str(text))
        with self._lock:
            self._recent.append(text)
            if self._file is not None:
                try:
                    self._file.write(text)
                    self._file.flush()
                except OSError:
                    pass

    def recent(self, limit: int = 2400) -> str:
        with self._lock:
            text = "".join(self._recent)
        return text[-limit:]

    def install_standard_streams(self, console_attached: bool = False) -> None:
        """接管空标准流；有终端时同时回显，避免窗口化打包后日志丢失。"""
        for name in ("stdout", "stderr"):
            current = getattr(sys, name, None)
            if current is None and console_attached:
                try:
                    current = open("CONOUT$", "w", encoding="utf-8",
                                   errors="replace", buffering=1)
                except OSError:
                    current = None
            if current is None or getattr(sys, "frozen", False):
                setattr(sys, name, _StartupStream(self, current))
        if getattr(sys, "stdin", None) is None and console_attached:
            try:
                sys.stdin = open("CONIN$", "r", encoding="utf-8",
                                 errors="replace")
            except OSError:
                pass

    def write_failure(self, text: str) -> Path | None:
        """把完整异常写到 startup-error.log；失败时只保留主启动日志。"""
        if self.dir is None:
            return None
        path = self.dir / "startup-error.log"
        body = (f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} =====\n"
                f"{_redact(text)}\n")
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            _rotate_if_needed(path)
            with open(path, "a", encoding="utf-8", errors="replace") as f:
                f.write(body)
            return path
        except OSError:
            self.write(body)
            return None

    def close(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None


class _StartupStream:
    """文件日志与原标准输出的双写代理，实现日志流需要的最小接口。"""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, log: StartupLog, echo) -> None:
        self._log = log
        self._echo = echo

    def write(self, text) -> int:
        if not isinstance(text, str):
            text = str(text)
        self._log.write(text)
        if self._echo is not None:
            try:
                self._echo.write(text)
                self._echo.flush()
            except (OSError, ValueError):
                pass
        return len(text)

    def flush(self) -> None:
        if self._echo is not None:
            try:
                self._echo.flush()
            except OSError:
                pass

    def isatty(self) -> bool:
        try:
            return bool(self._echo and self._echo.isatty())
        except (OSError, ValueError):
            return False

    def fileno(self) -> int:
        if self._echo is not None:
            return self._echo.fileno()
        raise OSError("启动日志流没有文件描述符")


def configure_taskbar_identity() -> None:
    """使用独立任务栏分组，避免窗口继承 python.exe 的图标与名称。"""
    if os.name != "nt":
        return
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [
            ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID(
            "LiveDataDeck.Desktop.1")
    except Exception:
        pass


def load_brand_icons(hinst=None) -> dict[str, int]:
    """加载窗口小图标和大图标；冻结版读 exe 资源，源码读 packaging/icon.ico。

    返回的图标句柄保留到进程退出，窗口类和 WM_SETICON 仍在使用时不能提前销毁。
    """
    if os.name != "nt":
        return {}
    user32 = ctypes.windll.user32
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadImageW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.LoadIconW.restype = ctypes.c_void_p
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    kernel32 = ctypes.windll.kernel32
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p

    if getattr(sys, "frozen", False):
        instance = hinst or kernel32.GetModuleHandleW(None)
        source = ctypes.c_void_p(1)  # PyInstaller 主图标资源 ID
        load_flags = 0
    else:
        instance = None
        icon_path = Path(__file__).resolve().parent.parent / "packaging" / "icon.ico"
        if not icon_path.exists():
            source = ctypes.c_void_p(32512)
            load_flags = 0
        else:
            source = ctypes.c_wchar_p(str(icon_path))
            load_flags = 0x00000010  # LR_LOADFROMFILE

    sizes = {
        "small": (user32.GetSystemMetrics(49) or 16,
                  user32.GetSystemMetrics(50) or 16),
        "big": (user32.GetSystemMetrics(11) or 32,
                user32.GetSystemMetrics(12) or 32),
    }
    icons: dict[str, int] = {}
    for name, (cx, cy) in sizes.items():
        handle = user32.LoadImageW(
            instance, source, 1, cx, cy, load_flags)
        if not handle:
            handle = user32.LoadImageW(
                None, ctypes.c_void_p(32512), 1, cx, cy, 0)
        if handle:
            icons[name] = handle
    return icons


def apply_console_brand_icon() -> bool:
    """只替换源码双击产生的独立控制台，不动 cmd / IDE 借用的终端窗口。"""
    if os.name != "nt" or getattr(sys, "frozen", False):
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return False
        processes = (ctypes.c_uint32 * 8)()
        count = kernel32.GetConsoleProcessList(processes, len(processes))
        if count != 1:
            return False
        configure_taskbar_identity()
        icons = load_brand_icons()
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
        if icons.get("small"):
            user32.SendMessageW(hwnd, 0x0080, 0, icons["small"])
        if icons.get("big"):
            user32.SendMessageW(hwnd, 0x0080, 1, icons["big"])
        return bool(icons)
    except Exception:
        return False


def no_window_kwargs() -> dict:
    """给会继承控制台的子进程隐藏黑窗；其它平台返回空参数。"""
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW",
                                     0x08000000)}


def format_startup_failure(exc: BaseException, address: str,
                           recent: str = "") -> str:
    """把常见监听错误翻译成下一步操作，其余异常保留类型与原始信息。"""
    raw = f"{type(exc).__name__}: {exc}"
    combined = f"{raw}\n{recent}"
    lowered = combined.lower()
    if ("10048" in combined or "errno 98" in lowered
            or "address already in use" in lowered
            or "only one usage of each socket address" in lowered
            or "通常每个套接字地址" in combined):
        return ("本地服务启动失败：端口已被其他程序占用。\n\n"
                "请退出占用该端口的实例，或在命令行使用 --port 9000 换一个端口。\n"
                "完整错误已写入启动日志。")
    if "10013" in combined or "permission denied" in lowered or "拒绝访问" in combined:
        return ("没有权限监听该地址。\n\n"
                "请检查端口是否被系统策略保留，或换用其他端口后重试。\n"
                "完整错误已写入启动日志。")
    if isinstance(exc, SystemExit):
        return (f"本地服务在就绪前退出（退出码 {exc.code}）。\n\n"
                "请打开日志目录查看 startup.log 与 startup-error.log；"
                "也可以换用其他端口启动。")
    message = str(exc).strip() or type(exc).__name__
    if len(message) > 700:
        message = message[:700] + "…"
    return (f"本地服务启动失败：{message}\n\n"
            "完整异常已写入 startup-error.log。")


if os.name == "nt":
    _WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p,
                                  ctypes.c_uint, ctypes.c_size_t,
                                  ctypes.c_ssize_t)

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class _MSG(ctypes.Structure):
        _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                    ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t),
                    ("time", ctypes.c_ulong), ("pt", _POINT)]

    class _RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                     ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", ctypes.c_uint), ("lpfnWndProc", _WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                    ("hCursor", ctypes.c_void_p),
                    ("hbrBackground", ctypes.c_void_p),
                    ("lpszMenuName", ctypes.c_wchar_p),
                    ("lpszClassName", ctypes.c_wchar_p)]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [("hdc", ctypes.c_void_p), ("fErase", ctypes.c_int),
                    ("rcPaint", _RECT), ("fRestore", ctypes.c_int),
                    ("fIncUpdate", ctypes.c_int),
                    ("rgbReserved", ctypes.c_ubyte * 32)]

    class _DRAWITEMSTRUCT(ctypes.Structure):
        _fields_ = [("CtlType", ctypes.c_uint), ("CtlID", ctypes.c_uint),
                    ("itemID", ctypes.c_uint), ("itemAction", ctypes.c_uint),
                    ("itemState", ctypes.c_uint),
                    ("hwndItem", ctypes.c_void_p), ("hDC", ctypes.c_void_p),
                    ("rcItem", _RECT), ("itemData", ctypes.c_size_t)]

    class _INITCOMMONCONTROLSEX(ctypes.Structure):
        _fields_ = [("dwSize", ctypes.c_ulong), ("dwICC", ctypes.c_ulong)]

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    _user32.CreateWindowExW.restype = ctypes.c_void_p
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                       ctypes.c_size_t, ctypes.c_ssize_t]
    _user32.SendMessageW.restype = ctypes.c_ssize_t
    _user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                     ctypes.c_size_t, ctypes.c_void_p]
    _user32.SetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    _user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    _user32.SetTimer.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                 ctypes.c_uint, ctypes.c_void_p]
    _user32.KillTimer.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    _user32.SetFocus.argtypes = [ctypes.c_void_p]
    _user32.GetDlgCtrlID.argtypes = [ctypes.c_void_p]
    _user32.InvalidateRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_bool]
    _user32.LoadImageW.restype = ctypes.c_void_p
    _user32.LoadIconW.restype = ctypes.c_void_p
    _kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    _gdi32.CreateSolidBrush.restype = ctypes.c_void_p
    _gdi32.CreateSolidBrush.argtypes = [ctypes.c_uint]
    _gdi32.CreatePen.restype = ctypes.c_void_p
    _gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    _gdi32.CreateFontW.restype = ctypes.c_void_p
    _gdi32.SelectObject.restype = ctypes.c_void_p
    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdi32.SetTextColor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _gdi32.RoundRect.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int]
    _gdi32.Rectangle.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int]
    _gdi32.MoveToEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                ctypes.c_int, ctypes.c_void_p]
    _gdi32.LineTo.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    _gdi32.Ellipse.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int]
    _gdi32.IntersectClipRect.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int]
    _gdi32.SaveDC.argtypes = [ctypes.c_void_p]
    _gdi32.RestoreDC.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.BeginPaint.restype = ctypes.c_void_p
    _user32.BeginPaint.argtypes = [ctypes.c_void_p,
                                   ctypes.POINTER(_PAINTSTRUCT)]
    _user32.EndPaint.argtypes = [ctypes.c_void_p,
                                 ctypes.POINTER(_PAINTSTRUCT)]
    _user32.FillRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT),
                                 ctypes.c_void_p]
    _user32.DrawTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                  ctypes.c_int, ctypes.POINTER(_RECT),
                                  ctypes.c_uint]
    _user32.DrawFocusRect.argtypes = [ctypes.c_void_p,
                                      ctypes.POINTER(_RECT)]
    _user32.GetClientRect.argtypes = [ctypes.c_void_p,
                                      ctypes.POINTER(_RECT)]
    _user32.ScreenToClient.argtypes = [ctypes.c_void_p,
                                       ctypes.POINTER(_POINT)]

    _BG = 0x00251E1B          # #1b1e25，COLORREF 为 BGR
    _BG_DEEP = 0x00181312     # #121318
    _PANEL_HI = 0x00392F2A    # #2a2f39
    _BORDER = 0x003E3430      # #30343e
    _TEXT = 0x00EEEBEC        # #ecebee
    _TEXT_2 = 0x00B1A9A9      # #a9a9b1
    _TEXT_3 = 0x00998E8E      # #8e8e99
    _PINK = 0x009972FB        # #fb7299
    _PINK_DARK = 0x00754FAD   # #d44f75
    _PINK_INK = 0x0019102A    # #2a1019
    _ERROR = 0x007E72D9       # #d9727e

    _WS_CHILD = 0x40000000
    _WS_VISIBLE = 0x10000000
    _WS_TABSTOP = 0x00010000
    _WS_POPUP = 0x80000000
    _WS_SYSMENU = 0x00080000
    _WS_EX_APPWINDOW = 0x00040000
    _ES_MULTILINE = 0x0004
    _ES_READONLY = 0x0800
    _ES_AUTOVSCROLL = 0x0040
    _WS_VSCROLL = 0x00200000
    _WS_BORDER = 0x00800000
    _SS_OWNERDRAW = 0x000D
    _SS_ETCHEDHORZ = 0x0010
    _BS_OWNERDRAW = 0x0000000B
    _BS_DEFPUSHBUTTON = 0x00000001
    _SW_HIDE = 0
    _SW_SHOW = 5
    _WM_DESTROY = 0x0002
    _WM_CLOSE = 0x0010
    _WM_PAINT = 0x000F
    _WM_COMMAND = 0x0111
    _WM_TIMER = 0x0113
    _WM_CTLCOLORSTATIC = 0x0138
    _WM_CTLCOLOREDIT = 0x0133
    _WM_DRAWITEM = 0x002B
    _WM_DPICHANGED = 0x02E0
    _WM_NCHITTEST = 0x0084
    _WM_SETFONT = 0x0030
    _HTCLIENT = 1
    _HTCAPTION = 2
    _ID_CANCEL = 2
    _ID_OK = 1
    _ID_OPEN_LOG = 1003
    _ID_WINDOW_CLOSE = 1004
    _IDC_ICON = 1101
    _IDC_TITLE = 1102
    _IDC_SUBTITLE = 1103
    _IDC_VERSION = 1104
    _IDC_STATUS = 1105
    _IDC_DETAIL = 1106
    _IDC_ADDRESS = 1107
    _IDC_HINT = 1108
    _IDC_ERROR = 1109
    _IDC_LOG = 1110
    _IDC_SEPARATOR = 1111
    _IDC_PROGRESS = 1112


def _register_private_ui_font(font_value: str) -> str:
    """进程私有加载界面字体，返回 GDI 家族名；失败时使用雅黑候选。"""
    fallback = "Microsoft YaHei UI"
    if font_value == "yahei" or os.name != "nt":
        return fallback
    try:
        from .fonts import read_family_name, resolve_font_path

        path = resolve_font_path(font_value)
        if path is None or not path.is_file():
            return fallback
        gdi32 = ctypes.windll.gdi32
        gdi32.AddFontResourceExW.restype = ctypes.c_int
        gdi32.AddFontResourceExW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
        # FR_PRIVATE：只供本进程使用，不写入系统字体表。
        if gdi32.AddFontResourceExW(str(path), 0x10, None):
            return read_family_name(path)
    except Exception:
        pass
    return fallback


class StartupWindow:
    """独立 UI 线程中的启动窗；非 Windows 或创建失败时自动退化为空操作。"""

    def __init__(self, version: str, address: str, log_dir: Path,
                 on_cancel=None, enabled: bool = True,
                 font_value: str = "") -> None:
        self.version = version
        self.address = address
        self.log_dir = Path(log_dir)
        self.on_cancel = on_cancel
        self.font_value = font_value
        self.enabled = bool(enabled and os.name == "nt")
        self.cancelled = threading.Event()
        self.closed = threading.Event()
        self.available = False
        self.error = ""
        self._ready = threading.Event()
        self._queue: queue.Queue = queue.Queue()
        self._hwnd = None
        self._thread = None
        if not self.enabled:
            self.closed.set()
            self._ready.set()
            return
        self._thread = threading.Thread(target=self._thread_main,
                                        name="startup-window", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)

    def set_stage(self, text: str, detail: str = "") -> None:
        self._queue.put(("stage", (text, detail)))

    def ready(self) -> None:
        self._queue.put(("ready", None))

    def show_error(self, summary: str, log_dir: Path) -> None:
        self._queue.put(("error", (summary, str(log_dir))))

    def close(self) -> None:
        self._queue.put(("close", None))

    def wait_closed(self, timeout: float | None = None) -> bool:
        return self.closed.wait(timeout)

    if os.name == "nt":
        def _thread_main(self) -> None:
            try:
                self._create_window()
                self.available = True
                self._ready.set()
                msg = _MSG()
                while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if not _user32.IsDialogMessageW(self._hwnd, ctypes.byref(msg)):
                        _user32.TranslateMessage(ctypes.byref(msg))
                        _user32.DispatchMessageW(ctypes.byref(msg))
            except Exception:
                self.available = False
                self.error = traceback.format_exc()
                self._ready.set()
                self.closed.set()
            finally:
                self._ready.set()
                self.closed.set()

        def _create_window(self) -> None:
            self._state = "loading"
            self._controls = {}
            self._fonts = []
            self._font_family = _register_private_ui_font(self.font_value)
            self._animation_start = time.monotonic()
            self._dpi = int(_user32.GetDpiForSystem() or 96)
            self._bg_brush = _gdi32.CreateSolidBrush(_BG)
            self._edit_brush = _gdi32.CreateSolidBrush(_BG_DEEP)
            self._wndproc = _WNDPROC(self._wnd_proc)
            hinst = ctypes.c_void_p(_kernel32.GetModuleHandleW(None))
            try:
                self._icons = load_brand_icons(hinst)
            except Exception:
                self._icons = {}
            wc = _WNDCLASSW()
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.hIcon = self._icons.get("big")
            wc.hCursor = _user32.LoadCursorW(None, ctypes.c_void_p(32512))
            wc.hbrBackground = self._bg_brush
            wc.lpszClassName = "LiveDataDeckStartupWindow"
            _user32.RegisterClassW(ctypes.byref(wc))

            icc = _INITCOMMONCONTROLSEX()
            icc.dwSize = ctypes.sizeof(icc)
            icc.dwICC = 0x20
            try:
                ctypes.windll.comctl32.InitCommonControlsEx(ctypes.byref(icc))
            except Exception:
                pass

            style = _WS_POPUP | _WS_SYSMENU
            self._hwnd = ctypes.c_void_p(_user32.CreateWindowExW(
                _WS_EX_APPWINDOW, wc.lpszClassName, "直播数据舱 · 启动",
                style, 0, 0, self._s(482), self._s(304),
                None, None, hinst, None))
            if not self._hwnd:
                raise OSError("无法创建启动窗口")
            if self._icons.get("small"):
                _user32.SendMessageW(
                    self._hwnd, 0x0080, 0, self._icons["small"])
            if self._icons.get("big"):
                _user32.SendMessageW(
                    self._hwnd, 0x0080, 1, self._icons["big"])

            self._create_controls(hinst)
            self._layout(client_height=286)
            _user32.ShowWindow(self._hwnd, _SW_SHOW)
            _user32.UpdateWindow(self._hwnd)
            _user32.SetTimer(self._hwnd, 1, 50, None)
            self._drain_messages()

        def _s(self, value: int) -> int:
            return max(1, int(round(value * self._dpi / 96)))

        def _make_font(self, size: int, weight: int = 400):
            return _gdi32.CreateFontW(
                -self._s(size), 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0,
                getattr(self, "_font_family", "Microsoft YaHei UI"))

        def _rebuild_fonts(self) -> None:
            old = self._fonts
            self._fonts = [self._make_font(20, 700), self._make_font(10),
                           self._make_font(12, 600), self._make_font(9),
                           self._make_font(10, 600)]
            font_types = (
                (_IDC_TITLE, 0), (_IDC_SUBTITLE, 1), (_IDC_VERSION, 1),
                (_IDC_STATUS, 2), (_IDC_DETAIL, 3), (_IDC_ADDRESS, 3),
                (_IDC_HINT, 3), (_IDC_ERROR, 3), (_IDC_LOG, 3),
                (_ID_CANCEL, 4), (_ID_OK, 4), (_ID_OPEN_LOG, 4),
                (_ID_WINDOW_CLOSE, 0),
            )
            for cid, index in font_types:
                hwnd = self._controls.get(cid)
                if hwnd:
                    _user32.SendMessageW(hwnd, _WM_SETFONT,
                                         self._fonts[index], None)
            for font in old:
                _gdi32.DeleteObject(font)

        def _create_control(self, class_name: str, text: str, style: int,
                            cid: int, hinst, ex_style: int = 0):
            hwnd = ctypes.c_void_p(_user32.CreateWindowExW(
                ex_style, class_name, text,
                _WS_CHILD | style, 0, 0, 10, 10,
                self._hwnd, ctypes.c_void_p(cid), hinst, None))
            self._controls[cid] = hwnd
            return hwnd

        def _create_controls(self, hinst) -> None:
            self._create_control("STATIC", "", _SS_OWNERDRAW | _WS_VISIBLE,
                                 _IDC_ICON, hinst)
            for cid, text in (
                (_IDC_TITLE, "直播数据舱"),
                (_IDC_SUBTITLE, "Live Data Deck"),
                (_IDC_VERSION, f"v{self.version}"),
                (_IDC_STATUS, "正在启动录制服务"),
                (_IDC_DETAIL, "正在初始化运行环境"),
                (_IDC_ADDRESS, self.address),
                (_IDC_HINT, "就绪后会自动打开浏览器"),
                (_IDC_LOG, ""),
            ):
                self._create_control("STATIC", text, _WS_VISIBLE, cid, hinst)
            self._create_control("STATIC", "", _SS_ETCHEDHORZ | _WS_VISIBLE,
                                 _IDC_SEPARATOR, hinst)
            self._create_control(
                "STATIC", "", _SS_OWNERDRAW | _WS_VISIBLE,
                _IDC_PROGRESS, hinst)

            self._create_control(
                "BUTTON", "取消启动",
                _WS_VISIBLE | _WS_TABSTOP | _BS_OWNERDRAW,
                _ID_CANCEL, hinst)
            self._create_control(
                "BUTTON", "打开日志目录",
                _WS_TABSTOP | _BS_OWNERDRAW,
                _ID_OPEN_LOG, hinst)
            self._create_control(
                "BUTTON", "关闭",
                _WS_TABSTOP | _BS_OWNERDRAW | _BS_DEFPUSHBUTTON,
                _ID_OK, hinst)
            self._create_control(
                "BUTTON", "×", _WS_VISIBLE | _BS_OWNERDRAW,
                _ID_WINDOW_CLOSE, hinst)
            self._create_control(
                "EDIT", "", _WS_TABSTOP | _WS_BORDER | _WS_VSCROLL
                | _ES_MULTILINE | _ES_AUTOVSCROLL | _ES_READONLY,
                _IDC_ERROR, hinst, ex_style=0x00000200)
            self._rebuild_fonts()

        def _place(self, cid: int, x: int, y: int, w: int, h: int) -> None:
            hwnd = self._controls.get(cid)
            if hwnd:
                _user32.SetWindowPos(
                    hwnd, None, self._s(x), self._s(y),
                    self._s(w), self._s(h), 0x0004 | 0x0010)

        def _window_for_client(self, client_h: int) -> tuple[int, int]:
            return self._s(482), self._s(client_h + 2)

        def _resize_window(self, client_h: int) -> int:
            width, height = self._window_for_client(client_h)
            work = _RECT()
            _user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)
            work_w = work.right - work.left
            work_h = work.bottom - work.top
            max_height = max(self._s(320), work_h - 20)
            height = min(height, max_height)
            actual_client_h = max(self._s(300), height - self._s(2))
            x = work.left + max(0, (work_w - width) // 2)
            y = work.top + max(0, (work_h - height) // 2)
            _user32.SetWindowPos(
                self._hwnd, None, x, y, width, height,
                0x0004 | 0x0040)
            return actual_client_h

        def _layout(self, client_height: int = 286) -> None:
            error = self._state == "error"
            client_height = self._resize_window(client_height)
            self._place(_IDC_ICON, 30, 48, 44, 44)
            self._place(_IDC_TITLE, 88, 48, 230, 30)
            self._place(_IDC_SUBTITLE, 90, 80, 220, 18)
            self._place(_IDC_VERSION, 330, 54, 108, 20)
            self._place(_ID_WINDOW_CLOSE, 438, 8, 32, 32)
            self._place(_IDC_SEPARATOR, 30, 112, 420, 1)
            self._place(_IDC_STATUS, 30, 130, 420, 26)
            self._place(_IDC_DETAIL, 30, 159, 420, 20)
            self._place(_IDC_ADDRESS, 30, 214, 420, 18)

            _user32.ShowWindow(self._controls[_ID_WINDOW_CLOSE], _SW_SHOW)
            for cid in (_IDC_HINT, _IDC_PROGRESS, _ID_CANCEL,
                        _ID_OPEN_LOG, _ID_OK, _IDC_ERROR, _IDC_LOG):
                hwnd = self._controls.get(cid)
                if hwnd:
                    _user32.ShowWindow(hwnd, _SW_HIDE)

            if error:
                compact = client_height < 380
                _user32.ShowWindow(
                    self._controls[_IDC_DETAIL],
                    _SW_HIDE if compact else _SW_SHOW)
                if compact:
                    self._place(_IDC_ADDRESS, 30, 158, 420, 18)
                    error_y = 182
                    error_h = max(40, client_height - 260)
                else:
                    _user32.ShowWindow(self._controls[_IDC_DETAIL], _SW_SHOW)
                    self._place(_IDC_ADDRESS, 30, 182, 420, 18)
                    error_y = 208
                    error_h = max(64, client_height - 316)
                self._place(_IDC_ERROR, 30, error_y, 420, error_h)
                log_y = error_y + error_h + 8
                self._place(_IDC_LOG, 30, log_y, 420, 22)
                button_y = client_height - 46
                self._place(_ID_OPEN_LOG, 30, button_y, 132, 32)
                self._place(_ID_OK, 354, button_y, 96, 32)
                for cid in (_IDC_ERROR, _IDC_LOG, _ID_OPEN_LOG, _ID_OK):
                    _user32.ShowWindow(self._controls[cid], _SW_SHOW)
            else:
                self._place(_IDC_PROGRESS, 30, 194, 420, 10)
                self._place(_IDC_HINT, 30, 256, 280, 20)
                self._place(_ID_CANCEL, 354, 248, 96, 32)
                for cid in (_IDC_HINT, _IDC_PROGRESS, _ID_CANCEL):
                    if self._state != "ready" or cid != _ID_CANCEL:
                        _user32.ShowWindow(self._controls[cid], _SW_SHOW)

        def _set_text(self, cid: int, text: str) -> None:
            hwnd = self._controls.get(cid)
            if hwnd:
                _user32.SetWindowTextW(hwnd, text)

        def _drain_messages(self) -> None:
            try:
                while True:
                    kind, payload = self._queue.get_nowait()
                    if kind == "stage" and self._state == "loading":
                        status, detail = payload
                        self._set_text(_IDC_STATUS, status)
                        self._set_text(_IDC_DETAIL, detail)
                    elif kind == "ready":
                        self._show_ready()
                    elif kind == "error":
                        summary, log_dir = payload
                        self._show_error(summary, log_dir)
                    elif kind == "close":
                        _user32.DestroyWindow(self._hwnd)
            except queue.Empty:
                pass

        def _show_ready(self) -> None:
            if self._state != "loading":
                return
            self._state = "ready"
            self._set_text(_IDC_STATUS, "服务已就绪")
            self._set_text(_IDC_DETAIL, "浏览器即将打开，也可以稍后从托盘打开界面")
            for cid in (_IDC_PROGRESS, _IDC_HINT, _ID_CANCEL):
                _user32.ShowWindow(self._controls[cid], _SW_HIDE)
            _user32.SetTimer(self._hwnd, 2, 500, None)

        def _show_error(self, summary: str, log_dir: str) -> None:
            if self._state == "error":
                return
            self._state = "error"
            self.log_dir = Path(log_dir)
            self._set_text(_IDC_STATUS, "启动失败")
            self._set_text(_IDC_DETAIL, "服务未能开始监听，请按下面的提示处理")
            self._set_text(
                _IDC_ERROR,
                f"{summary}\n\n启动日志目录（可选中复制）：\n{log_dir}")
            self._set_text(_IDC_LOG, "完整堆栈见 startup-error.log")
            _user32.ShowWindow(self._controls[_IDC_PROGRESS], _SW_HIDE)
            self._layout(client_height=420)
            _user32.SetFocus(self._controls[_ID_OK])

        def _confirm_cancel(self) -> None:
            if self._state == "error":
                _user32.DestroyWindow(self._hwnd)
                return
            answer = _user32.MessageBoxW(
                self._hwnd,
                "确定取消启动并退出直播数据舱吗？\n正在进行的初始化会停止，已开始的录制会正常收尾。",
                "取消启动", 0x00000004 | 0x00000020 | 0x00000100)
            if answer != 6:
                return
            self.cancelled.set()
            if self.on_cancel is not None:
                try:
                    self.on_cancel()
                except Exception:
                    pass
            _user32.DestroyWindow(self._hwnd)

        def _open_log_dir(self) -> None:
            try:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                os.startfile(str(self.log_dir))  # type: ignore[attr-defined]
            except OSError as exc:
                self._set_text(_IDC_LOG, f"无法打开日志目录：{exc}")

        def _draw_brand(self, hdc, rect: _RECT) -> int:
            """用圆角粉底和三根数据柱复刻网页品牌标识，避免依赖外部图片。"""
            side = min(rect.right - rect.left, rect.bottom - rect.top)
            x0, y0 = rect.left, rect.top
            x1, y1 = x0 + side, y0 + side
            brush = _gdi32.CreateSolidBrush(_PINK)
            pen = _gdi32.CreatePen(0, 1, _PINK)
            old_brush = _gdi32.SelectObject(hdc, brush)
            old_pen = _gdi32.SelectObject(hdc, pen)
            _gdi32.RoundRect(hdc, x0, y0, x1, y1,
                              self._s(12), self._s(12))
            white = _gdi32.CreateSolidBrush(0x00FFFFFF)
            old = _gdi32.SelectObject(hdc, white)
            bar_w = max(2, self._s(3))
            for bx, top, bottom in ((10, 20, 29), (17, 14, 30),
                                   (24, 18, 26)):
                left = x0 + self._s(bx)
                _gdi32.RoundRect(hdc, left, y0 + self._s(top),
                                 left + bar_w, y0 + self._s(bottom),
                                 bar_w, bar_w)
            _gdi32.SelectObject(hdc, old)
            _gdi32.DeleteObject(white)
            dot = _gdi32.CreateSolidBrush(0x00FFFFFF)
            _gdi32.SelectObject(hdc, dot)
            _gdi32.Ellipse(hdc, x0 + self._s(6), y0 + self._s(20),
                           x0 + self._s(11), y0 + self._s(25))
            _gdi32.SelectObject(hdc, old_brush)
            _gdi32.SelectObject(hdc, old_pen)
            _gdi32.DeleteObject(dot)
            _gdi32.DeleteObject(brush)
            _gdi32.DeleteObject(pen)
            return 1

        def _draw_progress(self, hdc, rect: _RECT) -> int:
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            saved_dc = _gdi32.SaveDC(hdc)
            track = _gdi32.CreateSolidBrush(_BG_DEEP)
            pen = _gdi32.CreatePen(0, 1, _BORDER)
            old_brush = _gdi32.SelectObject(hdc, track)
            old_pen = _gdi32.SelectObject(hdc, pen)
            _gdi32.RoundRect(hdc, rect.left, rect.top, rect.right,
                             rect.bottom, height, height)
            position = (time.monotonic() - self._animation_start) % 1.8
            segment = max(self._s(70), int(width * 0.28))
            travel = width + segment
            left = rect.left + int(travel * position / 1.8) - segment
            right = left + segment
            _gdi32.IntersectClipRect(hdc, rect.left + 1, rect.top + 1,
                                     rect.right - 1, rect.bottom - 1)
            pink = _gdi32.CreateSolidBrush(_PINK)
            old_pink = _gdi32.SelectObject(hdc, pink)
            _gdi32.RoundRect(hdc, left, rect.top, right, rect.bottom,
                             height, height)
            _gdi32.SelectObject(hdc, old_pink)
            _gdi32.DeleteObject(pink)
            _gdi32.SelectObject(hdc, old_brush)
            _gdi32.SelectObject(hdc, old_pen)
            _gdi32.DeleteObject(track)
            _gdi32.DeleteObject(pen)
            _gdi32.RestoreDC(hdc, saved_dc)
            return 1

        def _draw_close_button(self, item: _DRAWITEMSTRUCT) -> int:
            hdc = item.hDC
            rect = item.rcItem
            selected = bool(item.itemState & 0x0001)
            brush = _gdi32.CreateSolidBrush(
                _PANEL_HI if selected else _BG)
            _user32.FillRect(hdc, ctypes.byref(rect), brush)
            _gdi32.DeleteObject(brush)
            pen = _gdi32.CreatePen(0, 2, _TEXT_2)
            old = _gdi32.SelectObject(hdc, pen)
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            delta = self._s(6)
            _gdi32.MoveToEx(hdc, cx - delta, cy - delta, None)
            _gdi32.LineTo(hdc, cx + delta, cy + delta)
            _gdi32.MoveToEx(hdc, cx + delta, cy - delta, None)
            _gdi32.LineTo(hdc, cx - delta, cy + delta)
            _gdi32.SelectObject(hdc, old)
            _gdi32.DeleteObject(pen)
            return 1

        def _draw_button(self, item: _DRAWITEMSTRUCT) -> int:
            cid = item.CtlID
            if cid == _ID_WINDOW_CLOSE:
                return self._draw_close_button(item)
            primary = cid == _ID_OK
            selected = bool(item.itemState & 0x0001)
            focused = bool(item.itemState & 0x0010)
            disabled = bool(item.itemState & 0x0004)
            if primary:
                fill = _PINK_DARK if selected else _PINK
                text_color = _PINK_INK
                border = fill
            else:
                fill = _BG_DEEP if selected else _PANEL_HI
                text_color = _TEXT_3 if disabled else _TEXT
                border = _BORDER
            hdc = item.hDC
            brush = _gdi32.CreateSolidBrush(fill)
            pen = _gdi32.CreatePen(0, 1, border)
            old_brush = _gdi32.SelectObject(hdc, brush)
            old_pen = _gdi32.SelectObject(hdc, pen)
            rect = item.rcItem
            _gdi32.RoundRect(hdc, rect.left, rect.top, rect.right,
                             rect.bottom, self._s(8), self._s(8))
            _gdi32.SetBkMode(hdc, 1)
            _gdi32.SetTextColor(hdc, text_color)
            old_font = _gdi32.SelectObject(hdc, self._fonts[4])
            labels = {_ID_CANCEL: "取消启动", _ID_OK: "关闭",
                      _ID_OPEN_LOG: "打开日志目录"}
            text = labels.get(cid, "")
            _user32.DrawTextW(hdc, text, -1, ctypes.byref(rect),
                              0x0025)  # CENTER | VCENTER | SINGLELINE
            _gdi32.SelectObject(hdc, old_font)
            if focused and not disabled:
                focus = _RECT(rect.left + 5, rect.top + 5,
                              rect.right - 5, rect.bottom - 5)
                _user32.DrawFocusRect(hdc, ctypes.byref(focus))
            _gdi32.SelectObject(hdc, old_brush)
            _gdi32.SelectObject(hdc, old_pen)
            _gdi32.DeleteObject(brush)
            _gdi32.DeleteObject(pen)
            return 1

        def _wnd_proc(self, hwnd, msg, wparam, lparam):
            if msg == _WM_TIMER:
                if wparam == 1:
                    self._drain_messages()
                    if self._state == "loading":
                        _user32.InvalidateRect(
                            self._controls[_IDC_PROGRESS], None, False)
                elif wparam == 2:
                    _user32.KillTimer(hwnd, 2)
                    _user32.DestroyWindow(hwnd)
                return 0
            if msg == _WM_COMMAND:
                cid = wparam & 0xFFFF
                if cid == _ID_WINDOW_CLOSE:
                    _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
                    return 0
                if cid in (_ID_CANCEL, _ID_OK, 2):
                    if self._state == "ready" and cid == _ID_CANCEL:
                        return 0
                    self._confirm_cancel()
                    return 0
                if cid == _ID_OPEN_LOG:
                    self._open_log_dir()
                    return 0
            elif msg == _WM_CLOSE:
                if self._state == "ready":
                    _user32.DestroyWindow(hwnd)
                else:
                    self._confirm_cancel()
                return 0
            elif msg == _WM_CTLCOLORSTATIC:
                hdc = ctypes.c_void_p(wparam)
                cid = _user32.GetDlgCtrlID(ctypes.c_void_p(lparam))
                _gdi32.SetBkMode(hdc, 1)
                color = _TEXT_2
                if cid == _IDC_TITLE:
                    color = _TEXT
                elif cid == _IDC_STATUS:
                    color = _ERROR if self._state == "error" else _PINK
                elif cid in (_IDC_DETAIL, _IDC_ADDRESS):
                    color = _TEXT_2
                elif cid in (_IDC_SUBTITLE, _IDC_VERSION, _IDC_HINT,
                             _IDC_LOG):
                    color = _TEXT_3
                _gdi32.SetTextColor(hdc, color)
                return self._bg_brush
            elif msg == _WM_CTLCOLOREDIT:
                hdc = ctypes.c_void_p(wparam)
                _gdi32.SetBkMode(hdc, 2)
                _gdi32.SetTextColor(hdc, _TEXT)
                return self._edit_brush
            elif msg == _WM_DRAWITEM:
                item = ctypes.cast(lparam,
                                   ctypes.POINTER(_DRAWITEMSTRUCT)).contents
                if item.CtlID == _IDC_ICON:
                    return self._draw_brand(item.hDC, item.rcItem)
                if item.CtlID == _IDC_PROGRESS:
                    return self._draw_progress(item.hDC, item.rcItem)
                return self._draw_button(item)
            elif msg == _WM_PAINT:
                ps = _PAINTSTRUCT()
                hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
                rect = _RECT()
                _user32.GetClientRect(hwnd, ctypes.byref(rect))
                _user32.FillRect(hdc, ctypes.byref(rect), self._bg_brush)
                pen = _gdi32.CreatePen(0, 1, _BORDER)
                old = _gdi32.SelectObject(hdc, pen)
                y = self._s(113)
                _gdi32.MoveToEx(hdc, self._s(30), y, None)
                _gdi32.LineTo(hdc, rect.right - self._s(30), y)
                _gdi32.SelectObject(hdc, old)
                _gdi32.DeleteObject(pen)
                _user32.EndPaint(hwnd, ctypes.byref(ps))
                return 0
            elif msg == _WM_NCHITTEST:
                point = _POINT(ctypes.c_short(lparam & 0xFFFF).value,
                               ctypes.c_short((lparam >> 16) & 0xFFFF).value)
                _user32.ScreenToClient(hwnd, ctypes.byref(point))
                if point.y < self._s(40):
                    return _HTCAPTION
                return _HTCLIENT
            elif msg == _WM_DPICHANGED:
                self._dpi = int(wparam & 0xFFFF)
                self._rebuild_fonts()
                self._layout(420 if self._state == "error" else 302)
                return 0
            elif msg == _WM_DESTROY:
                _user32.KillTimer(hwnd, 1)
                for font in self._fonts:
                    _gdi32.DeleteObject(font)
                self._fonts = []
                _user32.PostQuitMessage(0)
                self.closed.set()
                return 0
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
