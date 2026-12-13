#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""动态战报流水线：MP4/animated_*.mp4 -> 加 BGM -> 横屏成片 -> 可选投稿 B 站。

与静态战报流水线（zhanbao_pipeline.py）行为一致：
日期归集、按主播轮转 BGM、副歌起播、1s 音画淡入淡出、封面、日志、自审、
失败重试、并发互斥、短场过滤、出片后自动投稿。

差异：素材本身是横向视频（数据看板动画，约 36s），因此
  - 不做竖屏缩放铺底，保持 1920x1080 横屏；
  - 视频时长由素材决定，BGM 从副歌起点连续播放同样时长（不足时回绕）；
  - 成片与状态文件全部独立，避免与静态战报互相干扰。

用法：
  python dynamic_pipeline.py                    # 扫描 MP4 目录，批量出片
  python dynamic_pipeline.py --mp4 "<路径>"      # 只处理指定动态战报（服务钩子用）
  python dynamic_pipeline.py --dry-run          # 只演练，不渲染、不投稿
  python dynamic_pipeline.py --audit            # 只体检
  python dynamic_pipeline.py --force            # 强制处理被过滤的短场
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import zhanbao_pipeline as zp   # 复用 ffmpeg 探测、副歌解析、BGM 索引、稳定等待
import paths                    # 统一路径解析（跟随服务配置）

#配置
_P = paths.media_dirs()
ROOT = _P["root"]
MP4_DIR = _P["mp4"]
OUT_DIR = _P["dyn_out"]
BACKUP_DIR = _P["dyn_backup"]
SKIP_DIR = _P["dyn_skip"]
STATE_DIR = _P["state"]
LOG_DIR = _P["logs"]
ROTATION_FILE = STATE_DIR / "bgm_rotation_dynamic.json"
LOCK_FILE = STATE_DIR / "dynamic.lock"
FAILED_FILE = STATE_DIR / "dynamic_failed.json"
LAST_RUN_FILE = STATE_DIR / "dynamic_last_run.json"
CONFIG_FILE = paths.publish_config_file()
PUBLISHER = SCRIPTS / "bili_publisher.py"

LOG_MAX_BYTES = 5 * 1024 * 1024
MAX_RETRIES = 3

CANVAS_W, CANVAS_H = 1920, 1080     # 横屏
FPS = 30
FADE = 1.0
CRF = 20
COVER_W, COVER_H = zp.COVER_W, zp.COVER_H   # 封面画布与静态战报共用（16:9 + 4:3 安全区）

# 旧版：animated_<主播>_live_<开播YYYYMMDD_HHMM>_<生成YYYYMMDD_HHMMSS>[_hash].mp4
# 新版：animated_<主播>_<生成YYYYMMDD_HHMMSS>[_hash].mp4（LiveDataDeck 1.6.8+ 去掉 live_ 段与开播时间）
DYN_RE = re.compile(
    r"^animated_(?P<person>.+?)_live_(?P<start>\d{8}_\d{4})_"
    r"(?P<gen>\d{8}_\d{6})(?:_(?P<tag>[0-9a-fA-F]{4,}))?$",
    re.I,
)
DYN_RE_PLAIN = re.compile(
    r"^animated_(?P<person>.+)_(?P<gen>\d{8}_\d{6})(?:_(?P<tag>[0-9a-fA-F]{4,}))?$",
    re.I,
)

_LOG_FH = None


def init_log() -> None:
    global _LOG_FH
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    p = LOG_DIR / f"dynamic_{datetime.now():%Y-%m-%d}.log"
    try:
        if p.stat().st_size > LOG_MAX_BYTES:
            tail = p.with_suffix(p.suffix + ".1")
            if tail.exists():
                tail.unlink()
            p.rename(tail)
    except OSError:
        pass
    _LOG_FH = open(p, "a", encoding="utf-8")


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    if _LOG_FH is not None:
        try:
            _LOG_FH.write(line + "\n")
            _LOG_FH.flush()
        except Exception:
            pass


def close_log() -> None:
    global _LOG_FH
    if _LOG_FH is not None:
        try:
            _LOG_FH.close()
        except Exception:
            pass
        _LOG_FH = None


#台账
def read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_json(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def key_of(p: Path) -> str:
    return p.name


def load_failed() -> dict:
    return read_json(FAILED_FILE)


def save_failed(d: dict) -> None:
    write_json(FAILED_FILE, d)


def mark_fail(failed: dict, p: Path, reason: str) -> int:
    k = key_of(p)
    cur = failed.get(k) or {"count": 0, "reason": ""}
    cur["count"] = int(cur.get("count", 0)) + 1
    cur["reason"] = reason[:300]
    cur["at"] = datetime.now().isoformat(timespec="seconds")
    failed[k] = cur
    return cur["count"]


def clear_fail(failed: dict, p: Path) -> None:
    failed.pop(key_of(p), None)


def is_abandoned(failed: dict, p: Path) -> bool:
    return int((failed.get(key_of(p)) or {}).get("count", 0)) >= MAX_RETRIES


class PipelineLock:
    """跨进程互斥锁。服务可能并发触发，不加锁会抢写同一输出/覆盖轮转状态。"""

    def __init__(self, path: Path, timeout: float = 900.0, stale: float = 1800.0):
        self.path = path
        self.timeout = timeout
        self.stale = stale

    def __enter__(self) -> "PipelineLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.time() + self.timeout
        waited = False
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except FileNotFoundError:
                    continue
                if age > self.stale:
                    log(f"[WARN] 清理陈旧锁（存在 {age:.0f}s，疑似进程被强杀）")
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                if time.time() >= deadline:
                    log(f"[SKIP] 另一实例运行中，等待 {self.timeout:.0f}s 超时，本次不执行")
                    raise SystemExit(0)
                if not waited:
                    log("[WAIT] 另一实例正在运行，排队等待…")
                    waited = True
                time.sleep(0.5)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}")
            if waited:
                log("[LOCK] 已获得执行权")
            return self

    def __exit__(self, *exc) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def load_rotation() -> dict[str, int]:
    return read_json(ROTATION_FILE)


def save_rotation(state: dict[str, int]) -> None:
    write_json(ROTATION_FILE, state)


#命名解析
def parse_name(p: Path) -> dict | None:
    """解析动态战报文件名，取主播、生成日期与场次时间。

    animated_乃琳Queen_live_20261206_1853_20261206_233625_bed49e.mp4（旧版）
      -> person=乃琳Queen, day=2026-12-06, stamp=233625,
         开播 2026-12-06 18:53, 生成 2026-12-06 23:36:25
    animated_贝拉kira_20261208_140053.mp4（新版，无 live_ 段）
      -> person=贝拉kira, day=2026-12-08, stamp=140053, 生成 2026-12-08 14:00:53

    新格式不含开播时间，start_dt 退化为生成时间——它仅作兼容保留，
    场次匹配统一由 bili_publisher 按文件名末尾时间戳 + records 完成。
    """
    m = DYN_RE.match(p.stem) or DYN_RE_PLAIN.match(p.stem)
    if not m:
        return None
    gen = m.group("gen")
    y, mo, d = int(gen[0:4]), int(gen[4:6]), int(gen[6:8])
    hh, mi, ss = int(gen[9:11]), int(gen[11:13]), int(gen[13:15])
    if not (1 <= mo <= 12 and 1 <= d <= 31 and hh < 24 and mi < 60 and ss < 60):
        return None
    try:
        gen_dt = datetime.strptime(gen, "%Y%m%d_%H%M%S")
        start_raw = m.groupdict().get("start")
        start_dt = (datetime.strptime(start_raw, "%Y%m%d_%H%M")
                    if start_raw else gen_dt)
    except ValueError:
        return None
    person = m.group("person").strip()
    if not person:
        return None
    return {"person": person, "day": f"{y:04d}-{mo:02d}-{d:02d}",
            "stamp": gen[9:15], "start_dt": start_dt, "gen_dt": gen_dt}


def out_paths(person: str, day: str, stamp: str) -> tuple[Path, Path]:
    base = f"{person}_{day}_{stamp}"
    return OUT_DIR / day / f"{base}.mp4", OUT_DIR / day / f"{base}_封面.jpg"


def has_output(src: Path) -> bool:
    info = parse_name(src)
    if not info:
        return False
    mp4, _ = out_paths(info["person"], info["day"], info["stamp"])
    return mp4.is_file() and mp4.stat().st_size > 10_000


#归集
def gather() -> int:
    """把 MP4 根目录的动态战报移入按生成日期命名的子目录。"""
    moved = 0
    for f in sorted(MP4_DIR.glob("animated_*.mp4")):
        if not f.is_file():
            continue
        info = parse_name(f)
        if not info:
            log(f"[WARN] 文件名不符合 animated_ 规则，跳过: {f.name}")
            continue
        if not zp.wait_stable(f, 20.0):
            log(f"[WARN] 文件大小未稳定（可能仍在写入），跳过: {f.name}")
            continue
        dst_dir = MP4_DIR / info["day"]
        dst = dst_dir / f.name
        if dst.exists():
            log(f"[SKIP] 已归集: {f.name}")
            continue
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            bak = BACKUP_DIR / info["day"]
            bak.mkdir(parents=True, exist_ok=True)
            if not (bak / f.name).exists():
                shutil.copy2(f, bak / f.name)
            shutil.move(str(f), str(dst))
            moved += 1
            log(f"[MOVE] {f.name} -> {info['day']}/")
        except Exception as e:
            log(f"[WARN] 归集失败: {f.name} | {type(e).__name__} {e}")
    return moved


def iter_videos():
    if not MP4_DIR.is_dir():
        return
    for day_dir in sorted(p for p in MP4_DIR.iterdir() if p.is_dir()):
        for f in sorted(day_dir.glob("animated_*.mp4")):
            yield f


def locate(raw: str) -> Path | None:
    p = Path(raw)
    if p.is_file():
        return p
    cand = MP4_DIR / raw
    if cand.is_file():
        return cand
    hits = list(MP4_DIR.rglob(Path(raw).name))
    return hits[0] if hits else None


#合成
def build_video(ffmpeg: str, src: Path, bgm: dict, chorus: tuple[float, float],
                out_mp4: Path, out_cover: Path) -> bool:
    vinfo = zp.probe(ffmpeg, src)
    dur = vinfo["duration"]
    if not dur or dur < 2.0:
        log(f"  [ERR] 无法读取视频时长或时长过短: {dur}")
        return False
    if not vinfo["width"] or not vinfo["height"]:
        log("  [ERR] 无法读取视频分辨率")
        return False

    start, end = chorus
    audio_len = zp.probe(ffmpeg, bgm["audio"])["duration"]
    if audio_len and end > audio_len:
        end = max(start + 5.0, audio_len - 0.2)
    if end <= start:
        log(f"  [ERR] 副歌段非法: {start}-{end}")
        return False

    dur = round(dur, 3)
    fade = min(FADE, dur / 4)
    fade_out_st = max(0.0, dur - fade)
    wrap = (not audio_len) or (start + dur > audio_len)

    vf = (
        f"[0:v]scale={CANVAS_W}:{CANVAS_H}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={CANVAS_W}:{CANVAS_H}:(ow-iw)/2:(oh-ih)/2:color=black,"
        f"fps={FPS},setsar=1,"
        f"fade=t=in:st=0:d={fade:.3f},"
        f"fade=t=out:st={fade_out_st:.3f}:d={fade:.3f},"
        f"format=yuv420p[vout]"
    )
    af = (
        f"[1:a]atrim={start:.3f}:{start + dur:.3f},asetpts=PTS-STARTPTS,"
        f"loudnorm=I=-16:TP=-1.5:LRA=11,"
        f"afade=t=in:st=0:d={fade:.3f},"
        f"afade=t=out:st={fade_out_st:.3f}:d={fade:.3f},"
        f"atrim=0:{dur:.3f}[aout]"
    )

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-hide_banner", "-y", "-loglevel", "error",
        "-i", str(src),
        # 副歌起点之后若不足视频时长，回绕整首续上，避免静音收尾
        "-stream_loop", "-1", "-i", str(bgm["audio"]),
        "-filter_complex", ";".join([vf, af]),
        "-map", "[vout]", "-map", "[aout]", "-t", f"{dur:.3f}",
        "-c:v", "libx264", "-preset", "medium", "-crf", str(CRF),
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-color_range", "tv", "-colorspace", "bt709",
        "-color_primaries", "bt709", "-color_trc", "bt709",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", str(out_mp4),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        log(f"  [ERR] 视频生成失败: {(r.stderr or '')[-1200:]}")
        return False

    # 封面：从成品抽一帧（避开淡入段），交 zp.make_cover 排成
    # 「16:9 画布 + 4:3 安全区卡片」——手机端 4:3 裁切不切主体。
    ss = f"{min(2.0, dur / 3):.2f}"
    tmp = out_cover.with_name(out_cover.stem + "_frame.png")
    cc = [ffmpeg, "-hide_banner", "-y", "-loglevel", "error",
          "-ss", ss, "-i", str(out_mp4), "-frames:v", "1", str(tmp)]
    r2 = subprocess.run(cc, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r2.returncode == 0 and tmp.is_file():
        if not zp.make_cover(tmp, out_cover):
            log("  [WARN] 封面排版失败，已保留原始抽帧")
        else:
            try:
                tmp.unlink()
            except OSError:
                pass
    else:
        log(f"  [WARN] 封面抽帧失败: {(r2.stderr or '')[-300:]}")

    log(f"  [OK] {out_mp4.name}  {CANVAS_W}x{CANVAS_H}  {dur:.1f}s  "
        f"BGM={bgm['name']}  起播 {start:.0f}s{'  回绕' if wrap else ''}")
    return True


#短场过滤
def short_reason(src: Path, person: str) -> str:
    """场次过短（开播即下播）时返回原因，交由调用方跳过出片。"""
    try:
        import bili_publisher as bp
        return bp.short_session(src, person, bp.load_config())
    except Exception as e:
        log(f"[WARN] 场次时长检查失败，按正常流程继续: {type(e).__name__} {e}")
        return ""


def archive_skipped(src: Path, day: str) -> None:
    try:
        dst_dir = SKIP_DIR / day
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        if dst.exists():
            dst = dst_dir / f"{src.stem}_{datetime.now():%H%M%S}{src.suffix}"
        shutil.move(str(src), str(dst))
        log(f"[SKIP] 动态战报已归档: {dst}")
    except Exception as e:
        log(f"[SKIP][WARN] 归档失败，保留原文件: {type(e).__name__} {e}")


#单条处理
def resolve_person_key(name: str, bgm_index: dict) -> str:
    """主播显示名 -> BGM 索引键（精确 -> 别名 -> 最长前缀）。"""
    k = zp.cjk_key(name)
    if k in bgm_index:
        return k
    alias = zp.PERSON_ALIAS.get(k)
    if alias and alias in bgm_index:
        log(f"[INFO] 主播「{name}」按别名归一到 BGM 主播「{alias}」")
        return alias
    hits = [bk for bk in bgm_index if k.startswith(bk)]
    if hits:
        best = max(hits, key=len)
        log(f"[INFO] 主播「{name}」按前缀归一到 BGM 主播「{best}」")
        return best
    return k


def process_one(ffmpeg: str, src: Path, day: str, bgm_index: dict,
                rotation: dict[str, int], dry_run: bool) -> tuple[str, str, str]:
    """对单条动态战报出片。返回 (状态, 主播名, 失败原因)，状态取 ok / skip / fail。"""
    info = parse_name(src)
    if not info:
        return "fail", "", "文件名不符合 animated_ 规则"
    person = info["person"]
    out_mp4, out_cover = out_paths(person, day, info["stamp"])
    if out_mp4.is_file() and out_mp4.stat().st_size > 10_000:
        log(f"[SKIP] 已存在成片: {out_mp4.name}")
        return "skip", person, ""

    key = resolve_person_key(person, bgm_index)
    songs = bgm_index.get(key)
    if not songs:
        reason = f"未匹配到主播「{person}」的 BGM"
        log(f"[WARN] {reason}，已知主播: {list(bgm_index)}")
        return "fail", person, reason
    i = rotation.get(key, 0) % len(songs)
    song = songs[i]
    if not song["chorus"]:
        reason = f"{song['name']} 缺副歌坐标"
        log(f"[WARN] {reason}，跳过")
        return "fail", person, reason

    log(f"[MAKE] {src.name} | 主播={person} | 场次={info['stamp']} | "
        f"BGM[{i + 1}/{len(songs)}]={song['name']}")
    if dry_run:
        log(f"  (dry) 目标 {out_mp4.name}，副歌 {song['chorus']}")
        return "ok", person, ""
    if build_video(ffmpeg, src, song, song["chorus"], out_mp4, out_cover):
        rotation[key] = i + 1
        save_rotation(rotation)
        return "ok", person, ""
    return "fail", person, "ffmpeg 渲染失败"


#投稿
def drain_publish_queue() -> None:
    """排空到期的待投稿件（间隔不足时排队的那部分）。失败不影响出片主流程。"""
    q = STATE_DIR / "publish_queue.json"
    publisher = SCRIPTS / "bili_publisher.py"
    if not q.is_file() or not publisher.is_file():
        return
    try:
        if not json.loads(q.read_text(encoding="utf-8")):
            return
    except Exception:
        return
    log("[QUEUE] 发现待投稿件，尝试排空")
    try:
        r = subprocess.run([sys.executable, str(publisher), "--drain"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=4200)
        for line in (r.stdout or "").splitlines():
            log(f"  {line}")
        if r.returncode not in (0, 1):
            log(f"[QUEUE] 排空未完成（退出码 {r.returncode}），稍后再试")
    except Exception as e:
        log(f"[QUEUE][WARN] 排空异常: {type(e).__name__} {e}")


def publish_after_make(mp4: Path, rec: dict) -> None:
    """出片成功后触发 B 站投稿（横屏动态稿，换用动态标题模板）。"""
    if not PUBLISHER.is_file():
        return
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not cfg.get("enabled", False):
            log("[PUBLISH] 投稿功能已关闭（publish_config.json enabled=false）")
            return
    except Exception as e:
        log(f"[PUBLISH][WARN] 读取投稿配置失败，跳过投稿: {e}")
        return
    if not mp4.is_file():
        log(f"[PUBLISH][WARN] 成片不存在，跳过投稿: {mp4.name}")
        return
    log(f"[PUBLISH] 出片完成，触发投稿: {mp4.name}")
    t0 = time.time()
    try:
        r = subprocess.run(
            [sys.executable, str(PUBLISHER), "--mp4", str(mp4), "--variant", "dynamic"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=4200,
        )
        for line in (r.stdout or "").splitlines():
            log(f"  {line}")
        if r.returncode == 3:
            log("[PUBLISH][DEFER] 触发B站投稿频率限制，稿件已出片待补发（冷却期内不再重试）")
            rec["items"].append({"file": mp4.name, "state": "publish_limited",
                                 "reason": "B站投稿频率限制，待补发"})
        elif r.returncode == 4:
            log("[PUBLISH][DEFER] 与上一条投稿间隔不足，已入队，稍后自动补投")
            rec["items"].append({"file": mp4.name, "state": "publish_queued",
                                 "reason": "投稿间隔不足，已入队"})
        elif r.returncode != 0:
            log(f"[PUBLISH][FAIL] 投稿失败（退出码 {r.returncode}）: {(r.stderr or '')[-600:]}")
            rec["items"].append({"file": mp4.name, "state": "publish_fail",
                                 "reason": "投稿失败"})
        else:
            log(f"[PUBLISH] 投稿完成，耗时 {time.time() - t0:.0f}s")
    except Exception as e:
        log(f"[PUBLISH][FAIL] 投稿异常: {type(e).__name__} {e}")


#自审
def audit_report(failed: dict, prev: dict) -> dict:
    rec = {"started": datetime.now().isoformat(timespec="seconds"), "finished": None,
           "pid": os.getpid(), "mode": "scan", "gathered": 0,
           "made": 0, "skipped": 0, "failed": 0, "abandoned": 0, "items": []}
    pending = len([p for p in MP4_DIR.glob("animated_*.mp4") if p.is_file()]) \
        if MP4_DIR.is_dir() else 0
    vids = list(iter_videos())
    missing = [v for v in vids if not has_output(v)]
    abandoned = [k for k, v in failed.items()
                 if int(v.get("count", 0)) >= MAX_RETRIES]
    retry = [k for k, v in failed.items()
             if 0 < int(v.get("count", 0)) < MAX_RETRIES]
    log(f"[AUDIT] 根目录待归集 {pending} 条 | 日期目录内未出片 {len(missing)} 条 | "
        f"待重试 {len(retry)} 条 | 已放弃 {len(abandoned)} 条")
    if prev and not prev.get("finished"):
        log(f"[AUDIT][WARN] 上次运行（{prev.get('started')}）未见结束记录，疑似异常中断")
    for v in missing[:5]:
        log(f"[AUDIT] 未出片: {v.name}")
    for k in abandoned[:5]:
        log(f"[AUDIT] 已放弃: {k}（{failed[k].get('reason', '')}）")
    return rec


#主流程
def _run() -> None:
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="强制处理被过滤的场次（如开播即下播的短场）")
    ap.add_argument("--mp4", default=None,
                    help="只处理指定动态战报（绝对路径，或 MP4 目录下的文件名）")
    ap.add_argument("--audit", action="store_true",
                    help="只做自审与日志检查，不出片、不动文件")
    args = ap.parse_args()

    if not args.dry_run:
        drain_publish_queue()
    with PipelineLock(LOCK_FILE):
        init_log()
        try:
            ffmpeg = zp.find_ffmpeg()
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            log(f"===== 动态战报流水线 {stamp} {'(DRY-RUN)' if args.dry_run else ''} "
                f"pid={os.getpid()} mode={'single' if args.mp4 else 'scan'} =====")
            log(f"[PATHS] {paths.describe()}")

            failed = load_failed()
            prev = read_json(LAST_RUN_FILE)
            rec = audit_report(failed, prev)
            rec["mode"] = "single" if args.mp4 else "scan"

            if args.audit:
                log("[AUDIT] 仅体检，未做任何改动")
                close_log()
                return

            bgm_index = zp.build_bgm_index()
            if not bgm_index:
                log(f"[FATAL] BGM 目录无可用音频: {zp.BGM_DIR}")
                close_log()
                sys.exit(1)
            rotation = load_rotation()

            if args.mp4:
                found = locate(args.mp4)
                if not found or not found.is_file():
                    log(f"[FATAL] 找不到指定动态战报: {args.mp4}")
                    close_log()
                    sys.exit(1)
                targets = [found]
                log(f"[INFO] 单文件模式: {found}")
            else:
                rec["gathered"] = 0 if args.dry_run else gather()
                targets = list(iter_videos())

            for src in targets:
                info = parse_name(src)
                if not info:
                    log(f"[WARN] 跳过无法解析的文件: {src.name}")
                    rec["failed"] += 1
                    continue
                day, person = info["day"], info["person"]

                if is_abandoned(failed, src):
                    log(f"[SKIP] 已放弃（连续失败 {failed[key_of(src)]['count']} 次）: {src.name}")
                    rec["abandoned"] += 1
                    continue

                why = short_reason(src, person)
                if why:
                    if args.force:
                        log(f"[AUDIT][WARN] {why}，按 --force 仍执行: {src.name}")
                    else:
                        log(f"[SKIP] {why}，不生成稿件: {src.name}")
                        if not args.dry_run:
                            archive_skipped(src, day)
                        rec["skipped"] += 1
                        clear_fail(failed, src)
                        if not args.dry_run:
                            save_failed(failed)
                        rec["items"].append({"file": key_of(src), "person": person,
                                             "state": "skip_short", "reason": why})
                        continue

                state, person, reason = process_one(
                    ffmpeg, src, day, bgm_index, rotation, args.dry_run)
                if state == "ok":
                    rec["made"] += 1
                    clear_fail(failed, src)
                    if not args.dry_run:
                        out_mp4, _ = out_paths(person, day, info["stamp"])
                        publish_after_make(out_mp4, rec)
                elif state == "skip":
                    rec["skipped"] += 1
                    clear_fail(failed, src)
                else:
                    rec["failed"] += 1
                    n = mark_fail(failed, src, reason)
                    log(f"[FAIL] {src.name} 第 {n} 次失败：{reason}"
                        + (f"（累计 {MAX_RETRIES} 次，下次不再自动重试）"
                           if n >= MAX_RETRIES else "（下次运行自动重试）"))
                if not args.dry_run:
                    save_failed(failed)
                rec["items"].append({"file": key_of(src), "person": person,
                                     "state": state, "reason": reason})

            rec["finished"] = datetime.now().isoformat(timespec="seconds")
            if not args.dry_run:
                write_json(LAST_RUN_FILE, rec)
            log(f"[SUMMARY] 归集 {rec['gathered']} 条 | 出片 {rec['made']} 条 | "
                f"跳过 {rec['skipped']} 条 | 失败 {rec['failed']} 条 | "
                f"放弃跳过 {rec['abandoned']} 条 | 耗时 {time.time() - t0:.1f}s")
            close_log()
        except SystemExit:
            close_log()
            raise
        except BaseException as e:
            log(f"[FATAL] 未捕获异常: {type(e).__name__} {e}")
            close_log()
            raise


def main() -> None:
    _run()


if __name__ == "__main__":
    main()
