"""开机自启动模块单元测试：命令拼装、平台判断与同步逻辑。

只测纯逻辑，不碰真实注册表：所有读写注册表的分支都在用例里替换成替身。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from recorder import autostart


def test_supported_follows_os_name(monkeypatch):
    """Windows 判定为支持，其它平台不支持。"""
    monkeypatch.setattr(autostart.os, "name", "nt")
    assert autostart.is_supported() is True
    monkeypatch.setattr(autostart.os, "name", "posix")
    monkeypatch.setattr(autostart.sys, "platform", "darwin")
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
    monkeypatch.setattr(autostart, "_platform_name", lambda: "windows")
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
    monkeypatch.setattr(autostart, "_platform_name", lambda: "windows")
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
    monkeypatch.setattr(autostart, "_platform_name", lambda: "other")
    autostart.set_enabled(True)   # 其它平台直接安全返回


def test_sync_enabled_rewrites_changed_path(monkeypatch):
    """开启状态下路径不一致时重写启动项。"""
    monkeypatch.setattr(autostart, "_platform_name", lambda: "windows")
    monkeypatch.setattr(autostart, "is_supported", lambda: True)
    monkeypatch.setattr(autostart, "startup_command", lambda: '"new" --no-browser')
    monkeypatch.setattr(autostart, "read_command", lambda: '"old" --no-browser')
    calls = []
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on))
    autostart.sync(True)
    assert calls == [True]


def test_sync_enabled_keeps_same_path(monkeypatch):
    """路径一致时不重复写注册表。"""
    monkeypatch.setattr(autostart, "_platform_name", lambda: "windows")
    monkeypatch.setattr(autostart, "is_supported", lambda: True)
    monkeypatch.setattr(autostart, "startup_command", lambda: '"same" --no-browser')
    monkeypatch.setattr(autostart, "read_command", lambda: '"same" --no-browser')
    calls = []
    monkeypatch.setattr(autostart, "set_enabled", lambda on: calls.append(on))
    autostart.sync(True)
    assert calls == []


def test_sync_disabled_removes_only_when_present(monkeypatch):
    """关闭时只在确有启动项的情况下删除。"""
    monkeypatch.setattr(autostart, "_platform_name", lambda: "windows")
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


@pytest.fixture
def linux_env(monkeypatch, tmp_path):
    """隔离 systemd 路径、身份和命令执行，返回可编排的命令记录。"""
    monkeypatch.setattr(autostart, "_platform_name", lambda: "linux")
    monkeypatch.setattr(autostart, "_is_root", lambda: False)
    monkeypatch.setattr(autostart, "_systemctl_path",
                        lambda: "/usr/bin/systemctl")
    monkeypatch.setattr(autostart, "SYSTEMD_RUN_DIR", tmp_path / "run-systemd")
    autostart.SYSTEMD_RUN_DIR.mkdir()
    monkeypatch.setattr(autostart, "SYSTEM_UNIT_DIR",
                        tmp_path / "etc-system-system")
    monkeypatch.setattr(autostart, "SYSTEM_UNIT_LIB_DIRS", ())
    user_dir = tmp_path / "user-config" / "systemd" / "user"
    monkeypatch.setattr(autostart, "_user_config_dir", lambda: user_dir)
    monkeypatch.setattr(autostart, "_unit_search_dirs",
                        lambda scope: ([autostart.SYSTEM_UNIT_DIR]
                                       if scope == "system" else [user_dir]))
    monkeypatch.setattr(autostart, "SYSTEM_LINGER_DIR",
                        tmp_path / "var-lib-linger")
    monkeypatch.setattr(autostart, "_linger_from_loginctl",
                        lambda username: False)
    cgroup_file = tmp_path / "cgroup"
    monkeypatch.setattr(autostart, "CGROUP_FILE", cgroup_file)
    monkeypatch.delenv("INVOCATION_ID", raising=False)

    calls = []
    responses = {}

    def fake_run(command, **kwargs):
        calls.append(list(command))
        args = list(command)
        scope = "user" if "--user" in args else "system"
        operation = next((arg for arg in args
                           if arg in {"enable", "disable", "restart",
                                      "is-enabled", "is-active",
                                      "daemon-reload"}), "")
        key = (scope, operation)
        response = responses.get(key)
        if callable(response):
            response = response(command)
        if response is None:
            if operation == "is-enabled":
                response = ("disabled", "", 1)
            elif operation == "is-active":
                response = ("inactive", "", 3)
            else:
                response = ("", "", 0)
        stdout, stderr, returncode = response
        return SimpleNamespace(stdout=stdout, stderr=stderr,
                               returncode=returncode)

    monkeypatch.setattr(autostart.subprocess, "run", fake_run)
    return {"calls": calls, "responses": responses, "user_dir": user_dir,
            "system_dir": autostart.SYSTEM_UNIT_DIR, "tmp": tmp_path,
            "cgroup_file": cgroup_file}


def test_linux_info_user_disabled_without_linger(linux_env):
    """普通用户无现有单元时选择用户级，并明确提示只能登录后运行。"""
    result = autostart.info()
    assert result["supported"] is True
    assert result["platform"] == "linux"
    assert result["enabled"] is False
    assert result["active"] is False
    assert result["scope"] == "user"
    assert result["linger"] is False
    assert "仅登录后运行" in result["reason"]
    assert all("--user" in command for command in linux_env["calls"])


def test_linux_info_prefers_existing_system_unit(linux_env):
    """已有系统级 unit 时，普通用户优先读取它而不是另建用户级实例。"""
    linux_env["system_dir"].mkdir(parents=True)
    unit = linux_env["system_dir"] / autostart.UNIT_NAME
    unit.write_text(
        "[Service]\nExecStart=/opt/venv/bin/python /opt/app/run.py\n",
        encoding="utf-8")
    linux_env["responses"][("system", "is-enabled")] = ("enabled", "", 0)
    linux_env["responses"][("system", "is-active")] = ("active", "", 0)

    result = autostart.info()
    assert result["scope"] == "system"
    assert result["enabled"] is True
    assert result["active"] is True
    assert result["linger"] is None
    assert result["command"].startswith("/opt/venv/bin/python")
    assert any(command[:2] == ["systemctl", "is-enabled"]
               for command in linux_env["calls"])
    assert not any("--user" in command for command in linux_env["calls"])


def test_linux_info_reports_missing_systemd(monkeypatch, linux_env):
    """没有 /run/systemd/system 或 systemctl 时不得报告支持。"""
    autostart.SYSTEMD_RUN_DIR.rmdir()
    result = autostart.info()
    assert result["supported"] is False
    assert result["reason"]
    assert autostart.is_supported() is False

    autostart.SYSTEMD_RUN_DIR.mkdir()
    monkeypatch.setattr(autostart, "_systemctl_path", lambda: None)
    result = autostart.info()
    assert result["supported"] is False
    assert "systemctl" in result["reason"]


def test_windows_info_and_other_platform(monkeypatch):
    """Windows info 保留注册表语义，其它平台返回空作用域和原因。"""
    monkeypatch.setattr(autostart, "_platform_name", lambda: "windows")
    monkeypatch.setattr(autostart, "read_command", lambda: '"C:\\app.exe"')
    result = autostart.info()
    assert result == {
        "supported": True, "platform": "windows", "enabled": True,
        "active": None, "scope": "windows", "linger": None,
        "reason": "已登记当前用户登录后启动", "command": '"C:\\app.exe"',
    }

    monkeypatch.setattr(autostart, "_platform_name", lambda: "other")
    result = autostart.info()
    assert result["supported"] is False
    assert result["platform"] == "other"
    assert result["scope"] == ""
    assert result["reason"]


def test_linux_info_linger_enabled_and_unknown(linux_env, monkeypatch):
    """linger 开启、无法探测分别给出不同说明，未知不等于 false。"""
    monkeypatch.setattr(autostart, "_linger_from_loginctl",
                        lambda username: True)
    result = autostart.info()
    assert result["linger"] is True
    assert "未登录时" in result["reason"]

    monkeypatch.setattr(autostart, "_linger_from_loginctl",
                        lambda username: None)
    no_linger_dir = linux_env["tmp"] / "no-linger-dir"
    no_linger_dir.mkdir()
    monkeypatch.setattr(autostart, "SYSTEM_LINGER_DIR", no_linger_dir)
    result = autostart.info()
    assert result["linger"] is False

    monkeypatch.setattr(autostart, "SYSTEM_LINGER_DIR",
                        linux_env["tmp"] / "missing-linger-dir")
    result = autostart.info()
    assert result["linger"] is None
    assert "无法确认 linger" in result["reason"]


def test_linux_info_enabled_runtime_is_not_persistent(linux_env):
    """enabled-runtime 不代表开机启用，info 与 sync 都不能跳过持久 enable。"""
    linux_env["user_dir"].mkdir(parents=True)
    (linux_env["user_dir"] / autostart.UNIT_NAME).write_text(
        "[Service]\nExecStart=/custom\n", encoding="utf-8")
    linux_env["responses"][("user", "is-enabled")] = (
        "enabled-runtime", "", 0)
    assert autostart.info()["enabled"] is False

    autostart.sync(True)
    assert any("enable" in command for command in linux_env["calls"])


def test_linux_info_surfaces_systemctl_failure(linux_env):
    """用户管理器不可达时返回可读原因，不把未知状态伪装成已停用。"""
    linux_env["responses"][("user", "is-enabled")] = (
        "", "Failed to connect to bus: No such file or directory", 1)
    result = autostart.info()
    assert result["enabled"] is False
    assert "Failed to connect to bus" in result["reason"]
    assert "用户级 systemd" in result["reason"]


def test_linux_set_enabled_creates_quoted_user_unit(linux_env, monkeypatch):
    """创建用户 unit 时引用路径、转义百分号，并依次 reload、enable。"""
    interp = linux_env["tmp"] / "venv %" / "python with spaces"
    script = linux_env["tmp"] / "app dir %" / "run.py"
    monkeypatch.setattr(autostart.sys, "executable", str(interp))
    monkeypatch.setattr(autostart, "__file__",
                        str(script.parent / "recorder" / "autostart.py"))

    autostart.set_enabled(True)

    unit_path = linux_env["user_dir"] / autostart.UNIT_NAME
    content = unit_path.read_text(encoding="utf-8")
    def quote(path):
        value = str(path).replace("\\", "\\\\").replace("%", "%%")
        return f'"{value}"'

    assert f"ExecStart={quote(interp.absolute())} {quote(script.resolve())}" in content
    assert "linux_update apply --systemd-pre" in content
    assert '"--host" "127.0.0.1"' in content
    assert '"--port" "8787"' in content
    assert "RestartPreventExitStatus=78" in content
    assert ' "--no-browser"' in content
    assert ' "--no-startup-window"' in content
    workdir = next(line for line in content.splitlines()
                   if line.startswith("WorkingDirectory="))
    assert workdir == f"WorkingDirectory={script.parent}".replace("%", "%%")
    assert not workdir.startswith('WorkingDirectory="')
    assert "WantedBy=default.target" in content
    operations = [command[command.index("--user") + 1]
                  for command in linux_env["calls"]]
    assert operations == ["daemon-reload", "enable"]


def test_packaging_installer_uses_systemd_pre_mode():
    """独立安装脚本与网页创建的 unit 必须采用相同的回滚阻断协议。"""
    root = Path(__file__).resolve().parents[2]
    text = (root / "packaging" / "install_linux_systemd.py").read_text(
        encoding="utf-8")
    assert "apply " in text
    assert "--systemd-pre --install-dir" in text
    assert "Path(sys.executable).absolute()" in text
    assert "Path(sys.executable).resolve()" not in text
    assert "RestartPreventExitStatus=78" in text


def test_linux_existing_unit_is_not_overwritten(linux_env):
    """已有管理员 unit 即使 ExecStart 过时，也只 enable，不覆盖内容。"""
    linux_env["user_dir"].mkdir(parents=True)
    unit = linux_env["user_dir"] / autostart.UNIT_NAME
    original = ("[Service]\nExecStart=/admin/custom run.py\n"
                "User=someone-else\n")
    unit.write_text(original, encoding="utf-8")

    autostart.sync(True)

    assert unit.read_text(encoding="utf-8") == original
    operations = [command[-2:] for command in linux_env["calls"]]
    assert ["enable", autostart.UNIT_NAME] in operations
    assert not any("daemon-reload" in command
                   for command in linux_env["calls"])


def test_linux_sync_enabled_does_not_reenable(linux_env):
    """已经启用且单元存在时，每次启动不重复调用 enable。"""
    linux_env["user_dir"].mkdir(parents=True)
    (linux_env["user_dir"] / autostart.UNIT_NAME).write_text(
        "[Service]\nExecStart=/custom\n", encoding="utf-8")
    linux_env["responses"][("user", "is-enabled")] = ("enabled", "", 0)

    autostart.sync(True)
    assert not any("enable" in command for command in linux_env["calls"])


def test_linux_set_enabled_failure_raises(linux_env):
    """enable 返回非零时抛出含 stderr 的 OSError。"""
    linux_env["responses"][("user", "enable")] = (
        "", "Permission denied", 1)
    with pytest.raises(OSError, match="Permission denied"):
        autostart.set_enabled(True)


def test_linux_disable_missing_unit_is_idempotent(linux_env):
    """disable 报告单元不存在时按已关闭处理；总线错误仍须抛出。"""
    linux_env["responses"][("user", "disable")] = (
        "", "Unit live-data-deck.service does not exist.", 1)
    autostart.set_enabled(False)

    linux_env["responses"][("user", "disable")] = (
        "", "Failed to connect to bus: No such file or directory", 1)
    with pytest.raises(OSError, match="connect to bus"):
        autostart.set_enabled(False)


def test_linux_root_uses_system_scope(linux_env, monkeypatch):
    """root 默认操作系统级 unit，WantedBy 为 multi-user.target。"""
    monkeypatch.setattr(autostart, "_is_root", lambda: True)
    autostart.set_enabled(True)
    unit = linux_env["system_dir"] / autostart.UNIT_NAME
    assert unit.exists()
    assert "WantedBy=multi-user.target" in unit.read_text(encoding="utf-8")
    assert all("--user" not in command for command in linux_env["calls"])


def test_restart_mode_requires_invocation_and_systemctl(linux_env, monkeypatch):
    """只有 INVOCATION_ID 与 systemctl 同时存在才认为由 systemd 托管。"""
    assert autostart.restart_mode() == "helper"
    monkeypatch.setenv("INVOCATION_ID", "abc")
    assert autostart.restart_mode() == "systemd"
    monkeypatch.setattr(autostart, "_systemctl_path", lambda: None)
    assert autostart.restart_mode() == "helper"


def test_request_restart_uses_cgroup_scope_and_unit(linux_env, monkeypatch):
    """重启当前 cgroup 中的实际单元；--no-block 避免重启命令被自身停机中断。"""
    monkeypatch.setenv("INVOCATION_ID", "invocation-1")
    linux_env["cgroup_file"].write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/"
        "app.slice/custom-live.service\n", encoding="utf-8")
    linux_env["responses"][("user", "restart")] = ("", "", 0)

    assert autostart.request_restart() is True
    assert linux_env["calls"] == [[
        "systemctl", "--user", "--no-block", "restart",
        "custom-live.service"]]


def test_request_restart_non_systemd_returns_false(linux_env):
    """非 systemd 环境不执行 restart，交由 run.py 使用独立 helper。"""
    assert autostart.request_restart() is False
    assert linux_env["calls"] == []
