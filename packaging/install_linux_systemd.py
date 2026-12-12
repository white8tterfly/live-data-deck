#!/usr/bin/env python3
"""生成或更新 Live Data Deck 的 systemd 服务。

用法（在安装目录、已激活的虚拟环境中）：
    sudo -E .venv/bin/python packaging/install_linux_systemd.py --user ldd
    .venv/bin/python packaging/install_linux_systemd.py --user "$USER" --scope user

脚本不处理密码、不修改防火墙，也不主动开放公网端口。系统级服务需要 root；
用户级服务如需未登录也运行，还要由管理员执行 loginctl enable-linger。
"""
from __future__ import annotations

import argparse
import getpass
import os
import grp
import pwd
import shlex
import subprocess
import sys
from pathlib import Path

APP_NAME = "live-data-deck.service"


def run(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    """执行系统命令；错误输出原样交给终端，不包含任何凭证。"""
    result = subprocess.run(args, text=True, capture_output=True, check=False)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SystemExit(f"命令失败：{shlex.join(args)}\n{detail}")
    return result


def quote(value: str) -> str:
    """转义 ExecStart 的单个参数；百分号在 unit 文件里会触发 specifier 展开。"""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def working_directory(path: Path) -> str:
    """WorkingDirectory 按整行路径读取，不能套用 ExecStart 的引号规则。"""
    text = str(path)
    if "\n" in text or "\r" in text:
        raise SystemExit("安装目录不能包含换行")
    return text.replace("%", "%%")


def main() -> int:
    parser = argparse.ArgumentParser(description="安装 Live Data Deck systemd 服务")
    parser.add_argument("--user", default=getpass.getuser(),
                        help="系统级服务运行用户；用户级模式忽略")
    parser.add_argument("--scope", choices=("system", "user"), default="system")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--host", default="127.0.0.1",
                        help="保持回环地址；公网暴露前请先配置 HTTPS 与访问鉴权")
    parser.add_argument("--enable-now", action="store_true",
                        help="同时 enable --now，并在用户级模式提示 linger")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    # resolve() 会把 venv/bin/python 展开成系统解释器，site-packages 随之丢失。
    python = Path(sys.executable).absolute()
    if not (root / "run.py").is_file():
        raise SystemExit("请在 Live Data Deck 安装目录内运行本脚本")
    if args.scope == "system" and os.geteuid() != 0:
        raise SystemExit("系统级安装需要 root；可改用 --scope user，或由管理员运行")
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        print("警告：当前将监听非回环地址。软件没有登录鉴权，请勿直接暴露公网。",
              file=sys.stderr)

    wanted_by = "multi-user.target" if args.scope == "system" else "default.target"
    if args.scope == "system":
        try:
            account = pwd.getpwnam(args.user)
            group_name = grp.getgrgid(account.pw_gid).gr_name
        except KeyError as exc:
            raise SystemExit(f"运行用户或其主组不存在：{args.user}") from exc
        user_line = f"User={args.user}\nGroup={group_name}\n"
    else:
        user_line = ""
    exec_pre = (f"{quote(str(python))} -m recorder.linux_update apply "
                f"--systemd-pre --install-dir {quote(str(root))}")
    exec_start = (f"{quote(str(python))} {quote(str(root / 'run.py'))} "
                  f"--host {quote(args.host)} --port {quote(str(args.port))} "
                  "--no-browser --no-startup-window")
    content = f"""[Unit]
Description=Live Data Deck
After=network-online.target

[Service]
Type=simple
{user_line}WorkingDirectory={working_directory(root)}
Environment=PYTHONUNBUFFERED=1
ExecStartPre={exec_pre}
ExecStart={exec_start}
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=78
TimeoutStopSec=1800
KillSignal=SIGTERM

[Install]
WantedBy={wanted_by}
"""
    if args.scope == "system":
        unit_path = Path("/etc/systemd/system") / APP_NAME
        systemctl = ["systemctl"]
    else:
        unit_path = Path.home() / ".config" / "systemd" / "user" / APP_NAME
        systemctl = ["systemctl", "--user"]
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(content, encoding="utf-8", newline="\n")
    print(f"已写入 {unit_path}")
    run([*systemctl, "daemon-reload"])
    if args.enable_now:
        # 分开执行：部分 systemd 版本对已存在 unit 的 enable --now 不会补建启用链接。
        run([*systemctl, "enable", APP_NAME])
        run([*systemctl, "start", APP_NAME])
        if args.scope == "user":
            username = getpass.getuser()
            print("提示：如需未登录也运行，请由管理员执行："
                  f"loginctl enable-linger {username}")
    else:
        print("接下来执行：" + shlex.join([*systemctl, "enable", "--now", APP_NAME]))
    print("查看状态：" + shlex.join([*systemctl, "status", APP_NAME, "--no-pager"]))
    print("查看日志：" + shlex.join(["journalctl", "-u", APP_NAME, "-f"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
