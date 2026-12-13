#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按当前封面规则重出封面（只覆盖 *_封面.jpg，不重渲染成片、不投稿）。

用法：
  python regen_cover.py --day 2026-12-11            # 该日静态+动态封面全部重出
  python regen_cover.py --day 2026-12-11 --dry-run  # 只打印配对结果
  python regen_cover.py --png <png> --out <jpg>      # 单张静态战报
  python regen_cover.py --mp4 <mp4> --out <jpg>      # 单条动态战报（抽帧后排版）
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import paths                    # noqa: E402
import zhanbao_pipeline as zp   # noqa: E402

_P = paths.media_dirs()
PNG_DIR = _P["png"]
STATIC_OUT = _P["static_out"]
DYN_OUT = _P["dyn_out"]

COVER_TAIL = "_封面.jpg"


def _stamp_of(name: str) -> str:
    """从 主播_2026-12-11_124442 里取 124442。"""
    parts = name.rsplit("_", 1)
    return parts[-1] if len(parts) == 2 else ""


def find_png(day: str, stem: str) -> Path | None:
    """按 6 位/4 位场次时间在 PNG/<day> 里找源战报。"""
    d = PNG_DIR / day
    if not d.is_dir():
        return None
    stamp = _stamp_of(stem)
    person = stem.rsplit("_", 2)[0] if stem.count("_") >= 2 else ""
    cands = [p for p in d.glob("*.png") if p.is_file() and person in p.name]
    if not cands:
        cands = [p for p in d.glob("*.png") if p.is_file()]
    for key in (stamp, stamp[:4]):
        if not key:
            continue
        hits = [p for p in cands if key in p.name]
        if hits:
            return sorted(hits)[0]
    return None


def frame_of(mp4: Path, ss: float = 2.0) -> Path | None:
    ffmpeg = zp.find_ffmpeg()
    tmp = Path(tempfile.gettempdir()) / f"_cover_frame_{mp4.stem}.png"
    r = subprocess.run(
        [ffmpeg, "-hide_banner", "-y", "-loglevel", "error",
         "-ss", f"{ss:.2f}", "-i", str(mp4), "-frames:v", "1", str(tmp)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0 or not tmp.is_file():
        print(f"  [ERR] 抽帧失败 {mp4.name}: {(r.stderr or '')[-200:]}")
        return None
    return tmp


def do_day(day: str, dry: bool) -> tuple[int, int]:
    ok = bad = 0
    jobs: list[tuple[str, Path, Path]] = []      # (kind, src, out)

    for cover in sorted((STATIC_OUT / day).glob(f"*{COVER_TAIL}")):
        stem = cover.name[: -len(COVER_TAIL)]
        png = find_png(day, stem)
        jobs.append(("static", png or Path(""), cover))
    for cover in sorted((DYN_OUT / day).glob(f"*{COVER_TAIL}")):
        mp4 = cover.with_name(cover.name[: -len(COVER_TAIL)] + ".mp4")
        jobs.append(("dynamic", mp4, cover))

    for kind, src, cover in jobs:
        tag = "STATIC" if kind == "static" else "DYN"
        if not src or not Path(src).is_file():
            print(f"[MISS] {tag} {cover.name}: 源文件不存在")
            bad += 1
            continue
        print(f"[{tag}] {Path(src).name} -> {cover.name}")
        if dry:
            ok += 1
            continue
        tmp_frame = None
        target = Path(src)
        if kind == "dynamic":
            tmp_frame = frame_of(Path(src))
            if not tmp_frame:
                bad += 1
                continue
            target = tmp_frame
        if zp.make_cover(target, cover):
            ok += 1
        else:
            bad += 1
            print(f"  [ERR] 封面生成失败 {cover.name}")
        if tmp_frame:
            try:
                tmp_frame.unlink()
            except OSError:
                pass
    return ok, bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default=None, help="日期目录，如 2026-12-11")
    ap.add_argument("--png", default=None)
    ap.add_argument("--mp4", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--ss", type=float, default=2.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.day:
        ok, bad = do_day(a.day, a.dry_run)
        print(f"\n完成：成功 {ok} 张，失败/缺失 {bad} 张")
        return 0 if bad == 0 else 1

    if not a.out:
        ap.error("--png/--mp4 需要同时给 --out")
    target = Path(a.png) if a.png else None
    if a.mp4:
        target = frame_of(Path(a.mp4), a.ss)
    if not target:
        return 1
    if a.dry_run:
        print(f"(dry) {target} -> {a.out}")
        return 0
    return 0 if zp.make_cover(target, Path(a.out)) else 1


if __name__ == "__main__":
    sys.exit(main())
