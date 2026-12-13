#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Image slideshow -> MP4 builder (pure ffmpeg, no ffprobe required).

Design: vertical/horizontal canvas, blurred-background letterbox (no content
cropping), crossfade between images, looping BGM with fade in/out.

Usage examples:
  python scripts/build_video.py --name c-lesson-01
  python scripts/build_video.py --name c-lesson-01 --size 1920x1080 --dur 4.5
  python scripts/build_video.py --name cover --images assets/covers --total 8
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
AUD_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}

ROOT = Path(__file__).resolve().parent.parent


def find_ffmpeg(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = []
    if os.name == "nt":
        candidates = [
            Path.home() / "AppData/Local/Programs/Python/Python310/Scripts/ffmpeg.exe",
            Path("C:/ffmpeg/bin/ffmpeg.exe"),
            Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe"),
        ]
    for c in candidates:
        if c.is_file():
            return str(c)
    sys.exit("[FATAL] ffmpeg not found. Install it or pass --ffmpeg <path>.")


def natural_key(p: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


def run_probe(ffmpeg: str, path: Path) -> dict:
    """Parse 'Duration' and video resolution from ffmpeg -i stderr."""
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    text = proc.stderr or ""
    info = {"duration": 0.0, "width": 0, "height": 0}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        info["duration"] = h * 3600 + mi * 60 + s
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    return info


def pick_bgm(bgm_arg: str | None, bgm_dir: Path) -> Path | None:
    if bgm_arg:
        p = Path(bgm_arg)
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        if p.is_file():
            return p
        # Fuzzy match by song-name substring across the BGM library.
        libs = [ROOT / "assets/bgm-library", bgm_dir]
        hits: list[Path] = []
        for d in libs:
            if d.is_dir():
                hits += [f for f in d.iterdir() if f.is_file() and bgm_arg.lower() in f.stem.lower()]
        if len(hits) == 1:
            print(f"[INFO] bgm matched by name -> {hits[0].name}")
            return hits[0]
        if len(hits) > 1:
            sys.exit("[FATAL] ambiguous --bgm, candidates:\n" + "\n".join(f"  - {h.name}" for h in hits))
        sys.exit(f"[FATAL] BGM not found: {bgm_arg}")
    if not bgm_dir.is_dir():
        return None
    files = sorted(
        [f for f in bgm_dir.iterdir() if f.is_file() and f.suffix.lower() in AUD_EXT],
        key=natural_key,
    )
    return files[0] if files else None


def main() -> None:
    ap = argparse.ArgumentParser(description="Build a slideshow MP4 from images + BGM.")
    ap.add_argument("--images", default=str(ROOT / "assets/images"), help="image folder or single image file")
    ap.add_argument("--bgm", default=None, help="BGM file (default: first audio in assets/bgm)")
    ap.add_argument("--bgm-dir", default=str(ROOT / "assets/bgm"))
    ap.add_argument("--out-dir", default=str(ROOT / "output"))
    ap.add_argument("--name", default="video", help="output slug")
    ap.add_argument("--size", default="1080x1920", help="canvas WxH (default 1080x1920 vertical)")
    ap.add_argument("--dur", type=float, default=4.0, help="seconds per image")
    ap.add_argument("--xfade", type=float, default=0.8, help="crossfade seconds")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--crf", type=int, default=20)
    ap.add_argument("--preset", default="medium")
    ap.add_argument("--total", type=float, default=None, help="force total seconds (single image: hold to this length)")
    ap.add_argument("--volume", type=float, default=1.0, help="BGM gain, e.g. 0.7")
    ap.add_argument("--fade-in", dest="fade_in", type=float, default=1.0)
    ap.add_argument("--fade-out", dest="fade_out", type=float, default=1.5)
    ap.add_argument("--blur", type=float, default=45.0, help="background blur sigma")
    ap.add_argument("--ffmpeg", default=None)
    args = ap.parse_args()

    ffmpeg = find_ffmpeg(args.ffmpeg)

    src = Path(args.images)
    if not src.is_absolute():
        src = (Path.cwd() / src).resolve()
    if src.is_file():
        images = [src]
    elif src.is_dir():
        images = sorted(
            [f for f in src.iterdir() if f.is_file() and f.suffix.lower() in IMG_EXT],
            key=natural_key,
        )
        if not images:
            sys.exit(f"[FATAL] no images in {src}")
    else:
        sys.exit(f"[FATAL] image source not found: {src}")

    w, h = (int(x) for x in args.size.lower().split("x"))
    if w % 2 or h % 2:
        sys.exit("[FATAL] width/height must be even numbers.")

    n = len(images)
    d = args.dur
    x = min(args.xfade, max(0.0, d - 0.5)) if n > 1 else 0.0

    bgm = pick_bgm(args.bgm, Path(args.bgm_dir))
    bgm_dur = run_probe(ffmpeg, bgm)["duration"] if bgm else 0.0

    if args.total:
        total = args.total
    elif n == 1:
        total = bgm_dur if bgm_dur > 0.5 else max(d, 5.0)
    else:
        total = n * d - (n - 1) * x

    total = round(total, 3)
    if total <= 0.5:
        sys.exit("[FATAL] computed duration too short.")

    fade_out = args.fade_out
    if total < fade_out + args.fade_in + 0.5:
        fade_out = max(0.3, total * 0.15)

    # ---- inputs
    cmd: list[str] = [ffmpeg, "-hide_banner", "-y", "-loglevel", "warning", "-stats"]
    for img in images:
        cmd += ["-framerate", str(args.fps), "-loop", "1", "-t", f"{d:.3f}", "-i", str(img)]
    if bgm:
        cmd += ["-stream_loop", "-1", "-i", str(bgm)]
        aidx = n
    else:
        aidx = None

    # ---- filter graph
    parts: list[str] = []
    for i in range(n):
        parts.append(
            f"[{i}:v]split=2[bg{i}][fg{i}];"
            f"[bg{i}]scale={w}:{h}:force_original_aspect_ratio=increase:flags=bicubic,"
            f"crop={w}:{h},gblur=sigma={args.blur},eq=brightness=-0.12:saturation=0.85[bgf{i}];"
            f"[fg{i}]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos[fgf{i}];"
            f"[bgf{i}][fgf{i}]overlay=(W-w)/2:(H-h)/2:shortest=1,"
            f"trim=duration={d:.3f},setpts=PTS-STARTPTS,"
            f"fps={args.fps},setsar=1,scale=out_range=tv:flags=lanczos,format=yuv420p[v{i}]"
        )

    if n == 1:
        parts.append("[v0]null[vout]")
    else:
        prev = "v0"
        for k in range(1, n):
            label = "vout" if k == n - 1 else f"x{k}"
            offset = k * (d - x)
            parts.append(
                f"[{prev}][v{k}]xfade=transition=fade:duration={x:.3f}:offset={offset:.3f}[{label}]"
            )
            prev = label

    if aidx is not None:
        parts.append(
            f"[{aidx}:a]atrim=0:{total:.3f},asetpts=N/SR/TB,"
            f"afade=t=in:st=0:d={args.fade_in:.3f},"
            f"afade=t=out:st={max(0.0, total - fade_out):.3f}:d={fade_out:.3f},"
            f"volume={args.volume:.3f}[aout]"
        )
    else:
        parts.append(
            f"anullsrc=channel_layout=stereo:sample_rate=48000,"
            f"atrim=0:{total:.3f},afade=t=in:st=0:d=0.3[aout]"
        )

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = (Path.cwd() / out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{date.today().isoformat()}_{args.name}.mp4"

    cmd += [
        "-filter_complex", ";\n".join(parts).replace(";\n", ";"),
        "-map", "[vout]", "-map", "[aout]",
        "-t", f"{total:.3f}",
        "-r", str(args.fps),
        "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-color_range", "tv", "-colorspace", "bt709",
        "-color_primaries", "bt709", "-color_trc", "bt709",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
        str(out_file),
    ]

    print(f"[INFO] ffmpeg     : {ffmpeg}")
    print(f"[INFO] images     : {n} -> {[p.name for p in images][:8]}{' ...' if n > 8 else ''}")
    print(f"[INFO] canvas     : {w}x{h} @ {args.fps}fps")
    print(f"[INFO] per-image  : {d}s, crossfade {x}s, total {total}s")
    print(f"[INFO] bgm        : {bgm.name if bgm else '(none, silent)'} ({bgm_dur:.2f}s)")
    print(f"[INFO] output     : {out_file}")

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        print("[FATAL] ffmpeg failed:\n" + (proc.stderr or "")[-4000:])
        sys.exit(proc.returncode)

    info = run_probe(ffmpeg, out_file)
    size_mb = out_file.stat().st_size / 1024 / 1024
    print(f"[OK] {out_file.name}  {info['width']}x{info['height']}  {info['duration']:.2f}s  {size_mb:.2f} MB")


if __name__ == "__main__":
    main()
