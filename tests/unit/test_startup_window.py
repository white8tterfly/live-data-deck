"""启动日志、启动模式和加载窗生命周期的单元测试。"""
from __future__ import annotations

import argparse
import sys
import types

import pytest

import run
from recorder import startup


@pytest.fixture(autouse=True)
def _block_native_message_box(monkeypatch):
    """单元测试不得在真实桌面弹出阻塞式系统对话框。"""
    monkeypatch.setattr(run, "_show_native_startup_error",
                        lambda summary, log_dir: None)


class _FakeStartup:
    """记录状态并可模拟取消的加载窗替身。"""

    def __init__(self, available: bool = False) -> None:
        self.available = available
        self.enabled = available
        self.cancelled = startup.threading.Event()
        self.closed = startup.threading.Event()
        self.stages = []
        self.errors = []
        self.ready_called = 0
        self.on_cancel = None

    def set_stage(self, text, detail=""):
        self.stages.append((text, detail))

    def ready(self):
        self.ready_called += 1

    def show_error(self, summary, log_dir):
        self.errors.append((summary, log_dir))

    def close(self):
        self.closed.set()

    def wait_closed(self, timeout=None):
        return self.closed.is_set()


def test_failure_summary_port_in_use():
    exc = SystemExit(1)
    summary = startup.format_startup_failure(
        exc, "http://127.0.0.1:8787/",
        "[Errno 10048] error while attempting to bind")
    assert "端口已被其他程序占用" in summary
    assert "--port 9000" in summary


def test_failure_summary_permission_and_unknown_exception():
    denied = startup.format_startup_failure(
        OSError(10013, "permission denied"), "127.0.0.1:8787")
    assert "没有权限监听" in denied
    other = startup.format_startup_failure(
        RuntimeError("web directory missing"), "127.0.0.1:8787")
    assert "web directory missing" in other
    assert "startup-error.log" in other


def test_startup_log_redacts_and_rotates(tmp_path):
    log = startup.StartupLog(tmp_path)
    log.write("SESSDATA=secret\nLLM_API_KEY: topsecret\n"
              "Cookie: SESSDATA=secret; bili_jct=csrf\n"
              "bili_jct=csrf2\nticket=ticket-secret&x=1\n"
              "refresh_token=refresh-secret\nnormal text\n")
    text = (tmp_path / "startup.log").read_text(encoding="utf-8")
    assert "secret" not in text
    assert "topsecret" not in text
    assert "csrf" not in text
    assert "csrf2" not in text
    assert "ticket-secret" not in text
    assert "refresh-secret" not in text
    assert "normal text" in text
    failure = log.write_failure("Traceback ...")
    assert failure == tmp_path / "startup-error.log"
    assert "Traceback" in failure.read_text(encoding="utf-8")


def test_startup_log_fallback_when_primary_not_writable(monkeypatch, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    fallback = tmp_path / "fallback"
    monkeypatch.setattr(startup, "_log_dir_candidates",
                        lambda: [blocked, fallback])
    log = startup.StartupLog()
    log.write("hello")
    assert log.dir == fallback
    assert (fallback / "startup.log").exists()


def test_stream_proxy_handles_none_stdout(monkeypatch, tmp_path):
    log = startup.StartupLog(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    log.install_standard_streams()
    print("stream works", flush=True)
    assert sys.stdout.isatty() is False
    assert "stream works" in (tmp_path / "startup.log").read_text(
        encoding="utf-8")


def test_no_window_kwargs_only_windows(monkeypatch):
    monkeypatch.setattr(startup.os, "name", "nt")
    flags = startup.no_window_kwargs()["creationflags"]
    assert flags & 0x08000000
    monkeypatch.setattr(startup.os, "name", "posix")
    assert startup.no_window_kwargs() == {}


def test_launch_context_non_frozen_is_other(monkeypatch):
    monkeypatch.setattr(run.os, "name", "nt")
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert run._launch_context() == "other"


def test_launch_context_explorer(monkeypatch):
    monkeypatch.setattr(run.os, "name", "nt")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(run.os, "getpid", lambda: 100)
    monkeypatch.setattr(run, "_parent_process_id", lambda pid: 200)
    monkeypatch.setattr(run, "_process_image_path",
                        lambda pid: r"C:\Windows\explorer.exe")
    assert run._launch_context() == "explorer"


def test_launch_context_terminal_and_unknown(monkeypatch):
    monkeypatch.setattr(run.os, "name", "nt")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(run.os, "getpid", lambda: 100)
    monkeypatch.setattr(run, "_parent_process_id", lambda pid: 200)
    monkeypatch.setattr(run, "_process_image_path",
                        lambda pid: r"C:\Windows\System32\cmd.exe")
    assert run._launch_context() == "terminal"
    monkeypatch.setattr(run, "_process_image_path", lambda pid: "")
    assert run._launch_context() == "other"


@pytest.mark.skipif(run.os.name != "nt", reason="Win32 图标资源")
def test_load_brand_icons_accepts_pointer_module(monkeypatch):
    """冻结版传入 c_void_p 模块句柄时不能再次包装造成 TypeError。"""
    ctypes = startup.ctypes
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
    icons = startup.load_brand_icons(ctypes.c_void_p(hinst))
    assert isinstance(icons, dict)
    assert icons.get("small") or icons.get("big")


def test_register_private_ui_font(monkeypatch):
    monkeypatch.setattr(startup.os, "name", "nt")

    class FakeAddFont:
        def __init__(self):
            self.paths = []
            self.restype = None
            self.argtypes = None

        def __call__(self, path, flags, reserved):
            self.paths.append((path, flags))
            return 1

    class FakeGdi:
        def __init__(self):
            self.AddFontResourceExW = FakeAddFont()

    gdi = FakeGdi()
    monkeypatch.setattr(startup.ctypes.windll, "gdi32", gdi, raising=False)
    family = startup._register_private_ui_font("smiley")
    assert family == "得意黑"
    assert gdi.AddFontResourceExW.paths[0][1] == 0x10
    assert "SmileySans-Oblique.ttf" in gdi.AddFontResourceExW.paths[0][0]

    assert startup._register_private_ui_font("yahei") == "Microsoft YaHei UI"
    assert len(gdi.AddFontResourceExW.paths) == 1
    assert startup._register_private_ui_font("missing.ttf") == "Microsoft YaHei UI"


def test_disabled_window_is_noop(tmp_path):
    window = startup.StartupWindow(
        "1.0", "http://127.0.0.1:8787/", tmp_path, enabled=False)
    assert window.available is False
    assert window.wait_closed(0.1) is True
    window.set_stage("ignored")
    window.show_error("ignored", tmp_path)
    window.close()


def test_run_server_create_app_failure_shows_error(monkeypatch, tmp_path):
    log = startup.StartupLog(tmp_path)
    window = _FakeStartup(available=True)
    args = argparse.Namespace(
        host="127.0.0.1", port=8787, url="http://127.0.0.1:8787/",
        no_browser=True)

    def boom(*, access_host="127.0.0.1"):
        raise RuntimeError("broken static directory")

    monkeypatch.setattr(run, "create_app", boom)
    code = run._run_server(args, log, window)
    assert code == 1
    assert window.errors
    assert "broken static directory" in window.errors[0][0]
    assert window.closed.is_set()
    assert (tmp_path / "startup-error.log").exists()


def test_run_server_lifespan_failure_shows_error(monkeypatch, tmp_path):
    log = startup.StartupLog(tmp_path)
    window = _FakeStartup(available=True)
    args = argparse.Namespace(
        host="127.0.0.1", port=8787, url="http://127.0.0.1:8787/",
        no_browser=True)

    class Server:
        started = False
        should_exit = True

        def __init__(self, config):
            pass

        def run(self):
            return None

    app = types.SimpleNamespace(state=types.SimpleNamespace())
    monkeypatch.setattr(run, "create_app", lambda *, access_host="127.0.0.1": app)
    monkeypatch.setattr(run.uvicorn, "Server", Server)
    monkeypatch.setattr(run, "_start_tray", lambda *a: None)
    monkeypatch.setattr(run, "_register_shutdown_route", lambda *a: None)
    code = run._run_server(args, log, window)
    assert code == 1
    assert window.errors
    assert "服务在就绪前停止" in window.errors[0][0]
    assert (tmp_path / "startup-error.log").exists()


def test_run_server_cancelled_before_create_app(monkeypatch, tmp_path):
    log = startup.StartupLog(tmp_path)
    window = _FakeStartup()
    window.cancelled.set()
    args = argparse.Namespace(
        host="127.0.0.1", port=8787, url="http://127.0.0.1:8787/",
        no_browser=True)
    called = []
    monkeypatch.setattr(run, "create_app", lambda: called.append(1))
    # 取消发生在 create_app 之后的检查点；用替身模拟初始化期间取消。
    def create_and_cancel():
        window.cancelled.set()
        return types.SimpleNamespace(router=types.SimpleNamespace(routes=[]))

    monkeypatch.setattr(run, "create_app", create_and_cancel)
    assert run._run_server(args, log, window) == 0
    assert window.errors == []


def test_browser_waits_for_started_and_no_browser(monkeypatch):
    class Server:
        started = True
        should_exit = False

    opened = []
    monkeypatch.setattr(run.webbrowser, "open",
                        lambda url: opened.append(url))
    window = _FakeStartup()
    run._start_browser_when_ready(
        Server(), "http://127.0.0.1:8787/", window, True)
    assert opened == ["http://127.0.0.1:8787/"]
    assert window.ready_called == 1

    opened.clear()
    window = _FakeStartup()
    run._start_browser_when_ready(
        Server(), "http://127.0.0.1:8787/", window, False)
    assert opened == []
    assert window.ready_called == 1


@pytest.mark.skipif(run.os.name != "nt", reason="Win32 原生窗口")
def test_real_window_error_and_close(tmp_path):
    """创建真实窗口，验证错误消息进入窗口并能通过 WM_COMMAND 关闭。"""
    window = startup.StartupWindow(
        "test", "http://127.0.0.1:8787/", tmp_path, enabled=True)
    if not window.available:
        pytest.skip("当前会话不允许创建原生窗口")
    try:
        window.show_error("端口被占用", tmp_path)
        window._ready.wait(0.2)
        deadline = startup.time.monotonic() + 2
        while window._state != "error" and startup.time.monotonic() < deadline:
            startup.time.sleep(0.05)
        assert window._state == "error"
        ctypes = startup.ctypes
        user32 = ctypes.windll.user32
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
            ctypes.c_void_p]
        assert user32.SendMessageW(window._hwnd, 0x007F, 0, 0)
        assert user32.SendMessageW(window._hwnd, 0x007F, 1, 0)
        ctypes.windll.user32.PostMessageW(
            window._hwnd, 0x0111, 1, 0)
        assert window.wait_closed(2) is True
    finally:
        window.close()
