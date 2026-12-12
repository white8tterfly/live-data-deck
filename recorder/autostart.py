"""开机自启动与服务重启方式探测。

Windows 在当前用户 Run 键登记启动命令。Linux 管理 systemd 单元：root 使用系统级，
普通用户优先沿用已有系统级单元，其次用户级单元，都没有时默认创建用户级单元。
其它平台保持空转。这里不调用 sudo，也不保存任何提权密码。
"""
from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

APP_NAME = "LiveDataDeck"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

UNIT_NAME = "live-data-deck.service"
SERVICE_NAME = UNIT_NAME
UNIT_NAMES = (UNIT_NAME, "LiveDataDeck.service")
SYSTEMD_RUN_DIR = Path("/run/systemd/system")
SYSTEM_UNIT_DIR = Path("/etc/systemd/system")
SYSTEM_UNIT_LIB_DIRS = (
    Path("/usr/local/lib/systemd/system"),
    Path("/usr/lib/systemd/system"),
    Path("/lib/systemd/system"),
)
SYSTEM_LINGER_DIR = Path("/var/lib/systemd/linger")
CGROUP_FILE = Path("/proc/self/cgroup")

if os.name == "nt":
    import winreg
else:
    winreg = None


class _UnitRef(NamedTuple):
    """一次单元选择的结果；path 为 None 表示磁盘上尚未找到单元。"""

    scope: str
    name: str
    path: Path | None


def _platform_name() -> str:
    # Windows 的注册表分支只认 os.name；Linux 还需要 sys.platform 区分其它 POSIX。
    if os.name == "nt":
        return "windows"
    if os.name == "posix" and sys.platform.startswith("linux"):
        return "linux"
    return "other"


def _is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)


def _systemctl_path() -> str | None:
    return shutil.which("systemctl")


def _linux_unavailable_reason() -> str:
    if not _systemctl_path():
        return "未找到 systemctl，无法管理 systemd 开机自启动"
    try:
        running = SYSTEMD_RUN_DIR.exists()
    except OSError:
        running = False
    if not running:
        return "当前系统未运行 systemd（缺少 /run/systemd/system），无法登记开机自启动"
    return ""


def is_supported() -> bool:
    """当前平台能否登记开机自启动；Linux 还要求 systemd 正在运行。"""
    platform = _platform_name()
    if platform == "windows":
        return True
    if platform == "linux":
        return not _linux_unavailable_reason()
    return False


def _program_arguments() -> list[str]:
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve())]
    script = Path(__file__).resolve().parent.parent / "run.py"
    interp = Path(sys.executable).absolute()
    if _platform_name() == "windows":
        pythonw = interp.with_name("pythonw.exe")
        if pythonw.exists():
            interp = pythonw
    return [str(interp), str(script)]


def startup_command() -> str:
    """返回 Windows Run 键使用的命令，程序路径加引号，参数保持原有写法。"""
    prefix = " ".join(f'"{arg}"' for arg in _program_arguments())
    return f'{prefix} --no-browser --no-startup-window'


def _user_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    xdg_path = Path(xdg) if xdg else None
    # XDG_CONFIG_HOME 按规范必须是绝对路径，相对值不能跟着工作目录写 unit。
    base = xdg_path if xdg_path is not None and xdg_path.is_absolute() \
        else Path.home() / ".config"
    return base / "systemd" / "user"


def _unit_search_dirs(scope: str) -> list[Path]:
    if scope == "system":
        return [SYSTEM_UNIT_DIR, *SYSTEM_UNIT_LIB_DIRS]
    return [
        _user_config_dir(),
        Path("/etc/systemd/user"),
        Path("/usr/local/lib/systemd/user"),
        Path("/usr/lib/systemd/user"),
    ]


def _path_exists(path: Path) -> bool:
    try:
        # mask 到 /dev/null 的单元是符号链接，普通 exists 会返回 False。
        return path.exists() or path.is_symlink()
    except OSError:
        return False


def _find_unit(scope: str) -> _UnitRef | None:
    for directory in _unit_search_dirs(scope):
        for name in UNIT_NAMES:
            path = directory / name
            if _path_exists(path):
                return _UnitRef(scope, name, path)
    return None


def _select_unit() -> _UnitRef:
    """系统级单元优先，避免已有部署被误建成第二个用户级实例。"""
    system_unit = _find_unit("system")
    if system_unit is not None:
        return system_unit
    if not _is_root():
        user_unit = _find_unit("user")
        if user_unit is not None:
            return user_unit
    scope = "system" if _is_root() else "user"
    return _UnitRef(scope, UNIT_NAME, None)


def _read_exec_start(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("ExecStart="):
            command = stripped.split("=", 1)[1].strip()
            return command or None
    return None


def read_command() -> str | None:
    """读取已登记的启动命令；没有登记、无法读取或平台不支持时返回 None。"""
    platform = _platform_name()
    if platform == "windows":
        if winreg is None:
            return None
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY,
                                0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, APP_NAME)
        except OSError:
            return None
        return str(value)
    if platform == "linux":
        return _read_exec_start(_select_unit().path)
    return None


def _invoke_systemctl(scope: str, args: list[str]):
    command = ["systemctl"]
    if scope == "user":
        command.append("--user")
    command.extend(args)
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(f"无法执行 {' '.join(command)}：{exc}") from exc


def _command_output_error(result) -> str:
    return (result.stderr or result.stdout or "").strip()


def _run_systemctl_checked(scope: str, args: list[str]) -> None:
    result = _invoke_systemctl(scope, args)
    if result.returncode == 0:
        return
    detail = _command_output_error(result) or f"退出码 {result.returncode}"
    raise OSError(f"systemctl {' '.join(args)} 失败：{detail}")


def _missing_unit_message(text: str) -> bool:
    lowered = text.lower()
    # “Failed to connect to bus: No such file or directory”说的是用户管理器，
    # 不能误判成单元未安装，否则界面会把权限 / 会话问题显示成“未开启”。
    connection_errors = (
        "connect to bus", "could not connect", "failed to connect",
        "access denied", "permission denied", "operation not permitted",
    )
    if any(marker in lowered for marker in connection_errors):
        return False
    markers = (
        "not found", "could not be found", "does not exist",
        "no such file", "not loaded", "找不到", "不存在",
    )
    return any(marker in lowered for marker in markers)


def _systemd_quote(value: str) -> str:
    """转义 ExecStart 的单个参数；百分号在 unit 文件里会触发 specifier 展开。"""
    escaped = (str(value)
               .replace("\\", "\\\\")
               .replace('"', '\\"')
               .replace("%", "%%"))
    return f'"{escaped}"'


def _working_directory_value(path: Path) -> str:
    # WorkingDirectory 不做 ExecStart 那种引号去除，引号会成为路径的一部分。
    text = str(path)
    if "\n" in text or "\r" in text:
        raise ValueError("工作目录不能包含换行")
    return text.replace("%", "%%")


def _unit_content(scope: str, host: str | None = None,
                  port: int | None = None) -> str:
    app_dir = Path(__file__).resolve().parent.parent
    if host is None:
        host = os.environ.get("LDD_BIND_HOST") or "127.0.0.1"
    if port is None:
        try:
            port = int(os.environ.get("LDD_BIND_PORT") or "8787")
        except ValueError:
            port = 8787
    exec_args = _program_arguments()
    if host:
        exec_args.extend(["--host", str(host)])
    if port:
        exec_args.extend(["--port", str(int(port))])
    exec_args.extend(["--no-browser", "--no-startup-window"])
    exec_start = " ".join(_systemd_quote(arg) for arg in exec_args)
    wanted_by = "default.target" if scope == "user" else "multi-user.target"
    python_exec = _systemd_quote(str(exec_args[0]))
    app_dir_value = _working_directory_value(app_dir)
    exec_pre = (f"{python_exec} -m recorder.linux_update apply "
                f"--systemd-pre --install-dir {_systemd_quote(str(app_dir))}")
    return (
        "[Unit]\n"
        "Description=Live Data Deck\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={app_dir_value}\n"
        f"ExecStartPre={exec_pre}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "RestartPreventExitStatus=78\n"
        "TimeoutStopSec=1800\n"
        "\n"
        "[Install]\n"
        f"WantedBy={wanted_by}\n"
    )


def _new_unit_path(scope: str) -> Path:
    directory = SYSTEM_UNIT_DIR if scope == "system" else _user_config_dir()
    return directory / UNIT_NAME


def _ensure_unit(ref: _UnitRef) -> tuple[_UnitRef, bool]:
    """只在单元缺失时以独占模式创建，管理员已有内容不会被覆盖。"""
    if ref.path is not None:
        return ref, False
    path = _new_unit_path(ref.scope)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(_unit_content(ref.scope))
    except FileExistsError:
        existing = _find_unit(ref.scope)
        if existing is not None:
            return existing, False
        raise OSError(f"systemd 单元已存在但无法读取：{path}")
    except OSError as exc:
        if ref.scope == "system" and not _is_root():
            raise OSError(
                f"无法写入系统级 unit {path}：{exc}；需要管理员权限，"
                "可由管理员手动创建，或改用用户级 unit") from exc
        raise OSError(f"无法写入 systemd unit {path}：{exc}") from exc
    return _UnitRef(ref.scope, UNIT_NAME, path), True


def _set_windows_enabled(on: bool) -> None:
    if winreg is None:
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


def set_enabled(on: bool) -> None:
    """启用或停用启动项；Linux 命令失败时抛出带 systemctl 输出的 OSError。"""
    platform = _platform_name()
    if platform == "windows":
        if is_supported() and winreg is not None:
            _set_windows_enabled(on)
        return
    if platform != "linux":
        return

    unavailable = _linux_unavailable_reason()
    if unavailable:
        raise OSError(unavailable)

    ref = _select_unit()
    if on:
        ref, created = _ensure_unit(ref)
        if created:
            _run_systemctl_checked(ref.scope, ["daemon-reload"])
        _run_systemctl_checked(ref.scope, ["enable", ref.name])
        return

    try:
        _run_systemctl_checked(ref.scope, ["disable", ref.name])
    except OSError as exc:
        # 关闭一个已经不存在的单元与 Windows 删除不存在的 Run 值一样，按成功处理。
        if _missing_unit_message(str(exc)):
            return
        raise


def _username() -> str:
    try:
        return getpass.getuser()
    except OSError:
        return Path.home().name


def _linger_from_loginctl(username: str) -> bool | None:
    if not shutil.which("loginctl"):
        return None
    try:
        result = subprocess.run(
            ["loginctl", "show-user", username,
             "--property=Linger", "--value"],
            capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = (result.stdout or "").strip().lower()
    if value in ("yes", "true", "1"):
        return True
    if value in ("no", "false", "0"):
        return False
    return None


def _linger_status(scope: str) -> bool | None:
    if scope != "user":
        return None
    username = _username()
    value = _linger_from_loginctl(username)
    if value is not None:
        return value
    marker = SYSTEM_LINGER_DIR / username
    try:
        if marker.exists():
            return True
        if SYSTEM_LINGER_DIR.is_dir():
            return False
    except OSError:
        pass
    return None


def _enabled_state(ref: _UnitRef) -> tuple[bool, str]:
    try:
        result = _invoke_systemctl(
            ref.scope, ["is-enabled", ref.name])
    except OSError as exc:
        return False, str(exc)
    state = (result.stdout or "").strip().splitlines()
    value = state[0].strip() if state else ""
    if value:
        # enabled-runtime 重启后失效，不能当作已完成开机登记。
        return value == "enabled", ""
    detail = _command_output_error(result)
    if ref.path is None and _missing_unit_message(detail):
        return False, ""
    if result.returncode != 0 and detail:
        return False, f"读取 systemd 启用状态失败：{detail}"
    return False, ""


def _active_state(ref: _UnitRef) -> tuple[bool | None, str]:
    try:
        result = _invoke_systemctl(ref.scope, ["is-active", ref.name])
    except OSError as exc:
        return None, str(exc)
    value = (result.stdout or "").strip().splitlines()
    state = value[0].strip() if value else ""
    known = {"active", "inactive", "failed", "activating", "deactivating",
             "reloading", "auto-restart"}
    if state in known:
        return state == "active", ""
    detail = _command_output_error(result)
    if result.returncode != 0 and detail and not _missing_unit_message(detail):
        return None, f"读取 systemd 运行状态失败：{detail}"
    return None, ""


def _base_info(platform: str) -> dict:
    return {
        "supported": False,
        "platform": platform,
        "enabled": False,
        "active": None,
        "scope": "",
        "linger": None,
        "reason": "",
    }


def info() -> dict:
    """返回启动项、运行状态、作用域和 linger 能力，查询失败也不向界面抛异常。"""
    platform = _platform_name()
    result = _base_info(platform)
    if platform == "windows":
        command = read_command()
        result.update(
            supported=True,
            enabled=command is not None,
            scope="windows",
            reason=("已登记当前用户登录后启动" if command is not None
                    else "未登记开机自启动"),
        )
        if command is not None:
            result["command"] = command
        return result

    if platform != "linux":
        result["reason"] = "当前平台不支持开机自启动"
        return result

    unavailable = _linux_unavailable_reason()
    if unavailable:
        result["reason"] = unavailable
        return result

    ref = _select_unit()
    enabled, enabled_error = _enabled_state(ref)
    active, active_error = _active_state(ref)
    linger = _linger_status(ref.scope)
    command = _read_exec_start(ref.path)
    errors = [text for text in (enabled_error, active_error) if text]

    result.update(
        supported=True,
        enabled=enabled,
        active=active,
        scope=ref.scope,
        linger=linger,
    )
    if command is not None:
        result["command"] = command

    if errors:
        reason = "；".join(errors)
        if ref.scope == "user":
            reason += "；用户级 systemd 可能未运行或当前会话无权访问"
    elif enabled:
        reason = "已启用开机自启动"
        if active is True:
            reason += "，服务当前正在运行"
        elif active is False:
            reason += "，服务当前未运行"
    else:
        reason = "未启用开机自启动"

    if ref.scope == "user" and not _is_root():
        if linger is False:
            reason += "；未启用 linger，仅登录后运行，可执行 loginctl enable-linger 允许未登录时启动"
        elif linger is True:
            reason += "；已启用 linger，可在未登录时随用户管理器启动"
        else:
            reason += "；无法确认 linger，未启用时仅登录后运行"
    elif ref.scope == "system" and not _is_root():
        reason += "；修改系统级 unit 可能需要管理员权限"

    result["reason"] = reason
    return result


def sync(enabled: bool) -> None:
    """按配置校正启动状态，同时保留管理员编写的 Linux unit 内容。"""
    platform = _platform_name()
    if platform == "linux":
        if not is_supported():
            return
        ref = _select_unit()
        if enabled:
            if ref.path is not None:
                already_enabled, _ = _enabled_state(ref)
                if already_enabled:
                    return
            # 创建走独占写入；已有 unit 的 ExecStart 不按当前路径重写。
            set_enabled(True)
        else:
            currently_enabled, state_error = _enabled_state(ref)
            if currently_enabled or state_error:
                set_enabled(False)
        return

    if not is_supported():
        return
    if enabled:
        if read_command() != startup_command():
            set_enabled(True)
    elif read_command() is not None:
        set_enabled(False)


def restart_mode() -> str:
    """当前实例由 systemd 托管且 systemctl 可用时返回 systemd，否则返回 helper。"""
    if _platform_name() != "linux":
        return "helper"
    if not os.environ.get("INVOCATION_ID", "").strip():
        return "helper"
    if not _systemctl_path():
        return "helper"
    return "systemd"


def _current_invocation() -> tuple[str | None, str | None]:
    """从 cgroup 取当前 unit，兼容系统服务以普通用户运行和用户级服务。"""
    try:
        lines = CGROUP_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, None
    scope = None
    unit = None
    for line in lines:
        path = line.split(":", 2)[-1]
        if path.startswith("/user.slice/") or "/user@" in path:
            scope = "user"
        elif path.startswith("/system.slice/"):
            scope = "system"
        for part in reversed(path.split("/")):
            if (part.endswith(".service")
                    and not part.startswith(("user@", "user-runtime-dir@"))):
                unit = part
                break
    return scope, unit


def request_restart() -> bool:
    """请求 systemd 重启当前单元；非 systemd 返回 False，命令失败抛 OSError。"""
    if restart_mode() != "systemd":
        return False
    cgroup_scope, cgroup_unit = _current_invocation()
    ref = _select_unit()
    scope = cgroup_scope or ref.scope
    name = cgroup_unit or ref.name
    _run_systemctl_checked(scope, ["--no-block", "restart", name])
    return True
