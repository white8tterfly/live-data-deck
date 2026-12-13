#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
待补发稿件批量补投
==================
用途：B 站返回 21566「投稿过于频繁」后，视频已出片但稿件未提交。
限制解除后，用本脚本把指定日期内「已出片但未进 published.json」的稿件依次补投。

特性：
1. 复用 bili_publisher 的台账/去重/主题/短场逻辑，已发布过的自动 SKIP。
2. 逐条投递，条与条之间留间隔（默认 120 秒），避免再次触发频率限制。
3. 一旦命中限流（退出码 3）立即停止，不继续尝试。
4. 支持 --dry-run 先看清单。

用法：
  python republish_pending.py --date 2026-12-11
  python republish_pending.py --date 2026-12-11 --dry-run
  python republish_pending.py --date 2026-12-11 --gap 180
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import paths            # noqa: E402
import bili_publisher as bp   # noqa: E402

PUBLISHER = _SCRIPTS / "bili_publisher.py"
_P = paths.media_dirs()
ROOT = _P["root"]


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def candidates(day: str) -> list[tuple[Path, str]]:
    """返回 (成片路径, variant)，variant 取 static / dynamic。"""
    out: list[tuple[Path, str]] = []
    for sub, variant in (("成片", "static"), ("成片动态", "dynamic")):
        d = ROOT / sub / day
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.mp4")):
            if f.stat().st_size < 10_000:
                continue
            out.append((f, variant))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="成片日期目录，如 2026-12-11")
    ap.add_argument("--gap", type=int, default=120, help="两条之间的间隔秒数（默认 120）")
    ap.add_argument("--dry-run", action="store_true", help="只列清单，不投稿")
    ap.add_argument("--limit", type=int, default=0, help="本次最多补投条数（0=不限）")
    args = ap.parse_args()

    until = bp.load_rate_limit()
    if until and not args.dry_run:
        log(f"[RATE] 仍处于投稿冷却期（解除 {until:%Y-%m-%d %H:%M}），不执行补发")
        log("[RATE] 确认限制已解除后先运行: python bili_publisher.py --clear-limit")
        sys.exit(3)

    todo: list[tuple[Path, str]] = []
    for f, variant in candidates(args.date):
        done, why = bp.already_published(f, backfill=not args.dry_run)
        if done:
            log(f"[SKIP] {f.name} | {why}")
            continue
        todo.append((f, variant))
    if args.limit > 0:
        todo = todo[:args.limit]

    if not todo:
        log(f"[DONE] {args.date} 没有待补发稿件")
        return
    log(f"[PLAN] {args.date} 待补发 {len(todo)} 条，间隔 {args.gap}s")
    for i, (f, v) in enumerate(todo, 1):
        log(f"  {i}. [{v}] {f.name}")
    if args.dry_run:
        return

    ok = fail = 0
    for i, (f, v) in enumerate(todo, 1):
        if i > 1:
            log(f"[WAIT] 间隔 {args.gap}s 后继续 …")
            time.sleep(args.gap)
        log(f"[REPUBLISH {i}/{len(todo)}] {f.name} ({v})")
        r = subprocess.run(
            [sys.executable, str(PUBLISHER), "--mp4", str(f), "--variant", v],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=4200,
        )
        for line in (r.stdout or "").splitlines():
            log(f"  {line}")
        if r.returncode == 0:
            ok += 1
        elif r.returncode == 3:
            fail += 1
            log("[RATE] 再次触发频率限制，停止补发；剩余稿件稍后再试")
            break
        else:
            fail += 1
            log(f"[FAIL] 退出码 {r.returncode}: {(r.stderr or '')[-500:]}")
    log(f"[SUMMARY] 成功 {ok} 条 | 失败 {fail} 条 | 计划 {len(todo)} 条")


if __name__ == "__main__":
    main()
