"""跨平台重启助手测试：进程会话、systemd 分支和主动退出语义。

测试只记录 Popen 参数并替换 uvicorn / 启动窗口，不会真正创建重启进程或停止服务。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

import run as run_module


@pytest.fixture
def popen_calls(monkeypatch):
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((list(command), kwargs))
        return object()

    monkeypatch.setattr(run_module.subprocess, "Popen", fake_popen)
    return calls


def test_linux_spawn_helper_starts_new_session(monkeypatch, popen_calls):
    """旧进程退出前启动的 helper 必须脱离控制终端和进程组。"""
    monkeypatch.setattr(run_module, "os", SimpleNamespace(
        name="posix", getcwd=lambda: "/opt/app"))

    run_module._spawn_restart_helper(123, "127.0.0.1", 8787)

    assert len(popen_calls) == 1
    command, kwargs = popen_calls[0]
    assert "--restart-helper" in command
    assert kwargs["start_new_session"] is True
    assert kwargs["creationflags"] == 0
    assert kwargs["cwd"] == "/opt/app"


def test_linux_final_instance_starts_new_session(monkeypatch, popen_calls):
    """helper 等待旧 PID 后拉起的新主进程也要进入独立会话。"""
    monkeypatch.setattr(run_module, "os", SimpleNamespace(
        name="posix", getcwd=lambda: "/opt/app"))
    monkeypatch.setattr(run_module, "_wait_for_process_exit", lambda pid: True)
    monkeypatch.setattr(run_module, "_program_prefix",
                        lambda: ["/usr/bin/python3", "/opt/app/run.py"])

    exit_code = run_module._run_restart_helper(123, "127.0.0.1", 8787)

    assert exit_code == 0
    assert len(popen_calls) == 1
    command, kwargs = popen_calls[0]
    assert command[-2:] == ["--no-browser", "--no-startup-window"]
    assert kwargs["start_new_session"] is True
    assert kwargs["creationflags"] == 0


def test_windows_spawn_flags_unchanged(monkeypatch, popen_calls):
    """Windows 仍优先使用原有 CREATE_NO_WINDOW + CREATE_BREAKAWAY_FROM_JOB。"""
    monkeypatch.setattr(run_module, "os", SimpleNamespace(
        name="nt", getcwd=lambda: "C:\\app"))

    run_module._spawn_restart_helper(123, "127.0.0.1", 8787)

    _, kwargs = popen_calls[0]
    no_window = getattr(run_module.subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert kwargs["creationflags"] == no_window | 0x01000000
    assert "start_new_session" not in kwargs


def test_systemd_restart_does_not_spawn_helper(monkeypatch):
    """systemd 托管时只请求服务重启，成功后才走优雅停机。"""
    events = []
    monkeypatch.setattr(run_module.autostart, "restart_mode",
                        lambda: "systemd")
    def request_systemd_restart():
        events.append("systemd")
        return True

    monkeypatch.setattr(run_module.autostart, "request_restart",
                        request_systemd_restart)

    def unexpected_helper(*args):
        raise AssertionError("systemd 模式不应启动重启助手")

    monkeypatch.setattr(run_module, "_spawn_restart_helper", unexpected_helper)

    run_module._request_service_restart(
        123, "127.0.0.1", 8787, lambda: events.append("shutdown"))

    assert events == ["systemd", "shutdown"]


def test_systemd_restart_failure_keeps_service_running(monkeypatch):
    """restart 请求失败时不能停机，前端才能收到错误并允许重试。"""
    shutdowns = []
    monkeypatch.setattr(run_module.autostart, "restart_mode",
                        lambda: "systemd")

    def fail_restart():
        raise OSError("unit is not available")

    monkeypatch.setattr(run_module.autostart, "request_restart", fail_restart)
    monkeypatch.setattr(run_module, "_spawn_restart_helper",
                        lambda *args: pytest.fail("不应回退启动 helper"))

    with pytest.raises(OSError, match="not available"):
        run_module._request_service_restart(
            123, "127.0.0.1", 8787, lambda: shutdowns.append(True))
    assert shutdowns == []


def test_helper_restart_keeps_existing_flow(monkeypatch):
    """非 systemd 仍先启动 helper，再触发同一个停机回调。"""
    events = []
    monkeypatch.setattr(run_module.autostart, "restart_mode",
                        lambda: "helper")
    monkeypatch.setattr(run_module, "_spawn_restart_helper",
                        lambda *args: events.append("helper"))

    run_module._request_service_restart(
        123, "127.0.0.1", 8787, lambda: events.append("shutdown"))

    assert events == ["helper", "shutdown"]


def test_active_shutdown_still_returns_zero(monkeypatch):
    """主动退出保持返回 0，配合 Restart=on-failure 不会被 systemd 再拉起。"""
    monkeypatch.setattr(run_module, "_register_shutdown_route",
                        lambda app, endpoint: None)
    monkeypatch.setattr(run_module, "_start_tray", lambda *args: None)
    monkeypatch.setattr(run_module, "_start_browser_when_ready",
                        lambda *args: None)
    monkeypatch.setattr(run_module, "_remove_tray_icon", lambda: None)

    class FakeServer:
        def __init__(self, config):
            self.should_exit = False
            self.started = True

        def run(self):
            app.state.request_shutdown()

    class ImmediateTimer:
        def __init__(self, interval, callback):
            self.callback = callback

        def start(self):
            self.callback()

    app = None

    def create_app(**kwargs):
        nonlocal app
        app = SimpleNamespace(state=SimpleNamespace(),
                              router=SimpleNamespace(routes=[]))
        return app

    monkeypatch.setattr(run_module, "create_app", create_app)
    monkeypatch.setattr(run_module.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(run_module.threading, "Timer", ImmediateTimer)

    startup = SimpleNamespace(
        cancelled=threading.Event(),
        set_stage=lambda *args: None,
        close=lambda: None,
    )
    args = SimpleNamespace(host="127.0.0.1", port=8787, no_browser=True,
                           url="http://127.0.0.1:8787/")

    assert run_module._run_server(args, SimpleNamespace(), startup) == 0
