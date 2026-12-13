#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
战报 PNG 实时监听器
===================
LiveDataDeck（127.0.0.1:8787）在每场直播结束后自动把战报 PNG 写入 report_dir。
该程序常驻监听该目录，一旦发现"写入完成"的新 PNG，立即调用 zhanbao_pipeline.py
出片，无需等待 12:00 / 00:00 定时任务。

判定"写入完成"：连续两次轮询文件大小不变，且 mtime 已超过 QUIET 秒。
避免读到服务尚未写完的半张图。

用法:
  python scripts/watch_png.py                 # 常驻监听（推荐开机自启）
  python scripts/watch_png.py --once          # 只跑一轮（补齐历史积压）
  python scripts/watch_png.py --interval 5    # 自定义轮询间隔
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import paths   # noqa: E402  统一路径解析（跟随服务配置）

_P = paths.media_dirs()
ROOT = _P["root"]
REPORT_DIR = _P["png"]
PIPELINE = _SCRIPTS / "zhanbao_pipeline.py"
LOG_DIR = _P["logs"]
LOCK_FILE = _P["state"] / "watcher.lock"
QUIET = 6.0          # 文件静默秒数
STABLE_POLLS = 2     # 连续几次大小不变才算写完


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / f"watch_{datetime.now():%Y-%m-%d}.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _pid_alive_windows(pid: int) -> bool:
    """用 Windows API 查询进程退出码，避免依赖第三方 psutil。"""
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    handle = ctypes.windll.kernel32.OpenProcess(
        process_query_limited_information, False, pid
    )
    if not handle:
        return False
    code = ctypes.c_ulong()
    ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(handle)
    return code.value == still_active


def _pid_alive_posix(pid: int) -> bool:
    """signal 0 不发送实际信号；无权限查询说明进程仍属于其他用户。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def pid_alive(pid: int) -> bool:
    """按平台判断 PID 是否存活。"""
    if paths.is_windows():
        return _pid_alive_windows(pid)
    return _pid_alive_posix(pid)


def acquire_lock() -> bool:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.is_file():
        try:
            old = int(LOCK_FILE.read_text(encoding="utf-8").strip() or 0)
        except Exception:
            old = 0
        if old and old != os.getpid() and pid_alive(old):
            log(f"[WARN] 已有监听器在运行 (pid={old})，本次退出")
            return False
        LOCK_FILE.unlink(missing_ok=True)
    LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")
    return True


def release_lock() -> None:
    try:
        if LOCK_FILE.is_file() and LOCK_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except Exception:
        pass


def snapshot() -> dict[str, tuple[int, float]]:
    """根目录下所有 PNG 的 (大小, mtime)。"""
    out: dict[str, tuple[int, float]] = {}
    if not REPORT_DIR.is_dir():
        return out
    for f in REPORT_DIR.glob("*.png"):
        try:
            st = f.stat()
            out[f.name] = (st.st_size, st.st_mtime)
        except OSError:
            pass
    return out


def run_pipeline(reason: str, force: bool = False) -> bool:
    log(f"[TRIGGER] {reason} -> 执行流水线{' (force)' if force else ''}")
    t0 = time.time()
    argv = [sys.executable, str(PIPELINE)] + (["--force"] if force else [])
    try:
        r = subprocess.run(
            argv,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=1800,
        )
    except subprocess.TimeoutExpired:
        log("[ERR] 流水线超时（>30min），已放弃本次")
        return False
    tail = [ln for ln in (r.stdout or "").splitlines() if ln.strip()][-6:]
    for ln in tail:
        log("  " + ln)
    if r.returncode != 0:
        log(f"[ERR] 流水线退出码 {r.returncode}: {(r.stderr or '')[-500:]}")
        return False
    log(f"[DONE] 流水线完成，耗时 {time.time() - t0:.1f}s")
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=8.0)
    ap.add_argument("--once", action="store_true", help="只检查并处理一轮后退出")
    args = ap.parse_args()

    if not REPORT_DIR.is_dir():
        sys.exit(f"[FATAL] 战报目录不存在: {REPORT_DIR}")
    if not PIPELINE.is_file():
        sys.exit(f"[FATAL] 流水线脚本不存在: {PIPELINE}")

    if not args.once and not acquire_lock():
        sys.exit(0)
    try:
        log(f"监听启动 | 目录={REPORT_DIR} | 间隔={args.interval}s | 静默门槛={QUIET}s")

        # 启动先补齐一次积压
        run_pipeline("启动自检（处理历史积压）")

        pending: dict[str, tuple[int, int]] = {}   # 文件名 -> (上次大小, 稳定计数)
        processed: set[str] = set()
        attempts: dict[str, int] = {}
        tick = 0

        while True:
            time.sleep(args.interval)
            tick += 1
            cur = snapshot()

            # 已消失的文件清出记录，允许同名文件重新出现时再次评估
            processed &= set(cur)
            for gone in [n for n in list(pending) + list(attempts) if n not in cur]:
                pending.pop(gone, None)
                attempts.pop(gone, None)

            fired = False
            for name, (size, mtime) in cur.items():
                if name in processed:
                    continue
                last = pending.get(name)
                cnt = last[1] + 1 if last and last[0] == size else 0
                pending[name] = (size, cnt)
                if cnt >= STABLE_POLLS - 1 and (time.time() - mtime) >= QUIET:
                    log(f"[NEW] 检测到战报 {name}（{size / 1024:.0f}KB，已稳定）")
                    ok = run_pipeline(f"新战报 {name}", force=True)   # 稳定性已由本程序保证
                    still_there = (REPORT_DIR / name).is_file()
                    if ok and not still_there:
                        processed.add(name)
                        pending.pop(name, None)
                        attempts.pop(name, None)
                    else:
                        attempts[name] = attempts.get(name, 0) + 1
                        log(f"[WARN] 未完成归集（第 {attempts[name]} 次尝试），下轮重试")
                        if attempts[name] >= 5:
                            log(f"[ERR] {name} 连续 5 次未成功，停止重试，需人工检查")
                            processed.add(name)
                    fired = True
                    break            # 一轮只触发一次，其余留给下一轮

            if args.once:
                break
            if not fired and tick % 40 == 0:
                log(f"[HEARTBEAT] 运行中，根目录待处理 {len(pending)} 张")
    except KeyboardInterrupt:
        log("收到中断，监听退出")
    finally:
        if not args.once:
            release_lock()


if __name__ == "__main__":
    main()
