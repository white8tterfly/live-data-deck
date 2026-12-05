"""网页重启接口与 run.py 重启守护进程测试。

不真的结束当前 pytest 进程：所有 Popen、进程等待均替换为记录参数的替身。
真实隔离实例的一次完整重启另由测试用例 TC-RSB-I04 手工 / 浏览器执行。
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock

import pytest

import run


@pytest.mark.tc("TC-RSB-E04")
def test_state_contains_process_boot_id(client):
    first = client.get("/api/state").json()["boot_id"]
    second = client.get("/api/state").json()["boot_id"]
    assert first and first == second


@pytest.mark.tc("TC-RSB-E02")
def test_restart_unsupported(client):
    r = client.post("/api/restart")
    assert r.status_code == 400
    assert "不支持网页重启" in r.json()["detail"]


@pytest.mark.tc("TC-RSB-I05")
def test_restart_prepares_helper_before_shutdown(client):
    calls = []

    def restart():
        calls.append("spawn")

    client.app.state.request_restart = restart
    r = client.post("/api/restart")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert calls == ["spawn"]


@pytest.mark.tc("TC-RSB-B02")
def test_restart_is_only_scheduled_once(client):
    calls = []
    client.app.state.request_restart = lambda: calls.append(1)
    assert client.post("/api/restart").status_code == 200
    assert client.post("/api/restart").status_code == 200
    assert calls == [1]


@pytest.mark.tc("TC-RSB-E01")
def test_restart_spawn_failure_keeps_service(client):
    def boom():
        raise RuntimeError("拒绝访问")

    client.app.state.request_restart = boom
    r = client.post("/api/restart")
    assert r.status_code == 400
    assert "拒绝访问" in r.json()["detail"]
    assert client.app.state.restart_requested is False
    assert client.post("/api/restart").status_code == 400


@pytest.mark.tc("TC-RSB-I02")
def test_restart_command_source(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "argv", [str(run.Path(run.__file__).resolve())])
    cmd = run._restart_command(4321, "0.0.0.0", 9001)
    assert cmd[0] == sys.executable
    assert cmd[1].endswith("run.py")
    assert cmd[2:] == ["--restart-helper", "4321",
                       "--host", "0.0.0.0", "--port", "9001",
                       "--no-startup-window"]


@pytest.mark.tc("TC-RSB-I03")
def test_restart_command_frozen(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\App\LiveDataDeck.exe")
    cmd = run._restart_command(4321, "127.0.0.1", 8787)
    assert cmd == [r"C:\App\LiveDataDeck.exe", "--restart-helper", "4321",
                   "--host", "127.0.0.1", "--port", "8787",
                   "--no-startup-window"]


@pytest.mark.tc("TC-RSB-I02", "TC-RSB-I03")
def test_spawn_helper_uses_detached_flags_and_cwd(monkeypatch, tmp_path):
    seen = {}

    class Proc:
        pass

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        seen.update(kwargs)
        return Proc()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(run.Path(run.__file__).resolve())])
    monkeypatch.setattr(run.subprocess, "Popen", fake_popen)
    run._spawn_restart_helper(99, "127.0.0.1", 8799)
    assert seen["cmd"][:2] == [sys.executable, str(run.Path(run.__file__).resolve())]
    assert seen["cmd"][2:4] == ["--restart-helper", "99"]
    assert seen["cwd"] == str(tmp_path)
    assert seen["close_fds"] is True
    if run.os.name == "nt":
        assert seen["creationflags"] & 0x08000000
        assert seen["creationflags"] & 0x01000000


@pytest.mark.tc("TC-RSB-E01")
def test_spawn_helper_oserror_is_readable(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError(5, "拒绝访问")

    monkeypatch.setattr(run.subprocess, "Popen", boom)
    with pytest.raises(RuntimeError, match="无法启动重启辅助进程"):
        run._spawn_restart_helper(99, "127.0.0.1", 8799)


@pytest.mark.tc("TC-RSB-I04")
def test_helper_launches_with_no_browser_after_wait(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(run, "_wait_for_process_exit", lambda pid: True)

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["cwd"] = kwargs["cwd"]
        return object()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run.subprocess, "Popen", fake_popen)
    assert run._run_restart_helper(123, "127.0.0.1", 8799) == 0
    assert seen["cmd"][-6:-2] == ["--host", "127.0.0.1", "--port", "8799"]
    assert "--no-browser" in seen["cmd"]
    assert "--no-startup-window" in seen["cmd"]
    assert "--restart-helper" not in seen["cmd"]
    assert seen["cwd"] == str(tmp_path)


@pytest.mark.tc("TC-RSB-E03")
def test_helper_wait_timeout_does_not_launch(monkeypatch):
    launched = []
    monkeypatch.setattr(run, "_wait_for_process_exit", lambda pid: False)
    monkeypatch.setattr(run.subprocess, "Popen",
                        lambda *a, **k: launched.append(a))
    assert run._run_restart_helper(123, "127.0.0.1", 8799) == 1
    assert launched == []


@pytest.mark.tc("TC-RSB-E03")
def test_windows_wait_missing_process_is_safe(monkeypatch):
    if run.os.name != "nt":
        pytest.skip("Windows 句柄路径")

    k32 = MagicMock()
    k32.OpenProcess.return_value = 0
    monkeypatch.setattr(run.ctypes, "WinDLL", lambda *a, **k: k32)
    monkeypatch.setattr(run.ctypes, "get_last_error", lambda: 87)
    assert run._wait_for_process_exit(4242) is True


@pytest.mark.tc("TC-RSB-E03")
def test_windows_wait_timeout_returns_false(monkeypatch):
    if run.os.name != "nt":
        pytest.skip("Windows 句柄路径")

    k32 = MagicMock()
    k32.OpenProcess.return_value = 123
    k32.WaitForSingleObject.return_value = 0x00000102
    monkeypatch.setattr(run.ctypes, "WinDLL", lambda *a, **k: k32)
    assert run._wait_for_process_exit(4242, timeout=2.5) is False
    k32.WaitForSingleObject.assert_called_once_with(123, 2500)
    k32.CloseHandle.assert_called_once_with(123)
