#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
战报自动发布流水线
==================
1. 扫描 PNG 根目录下新生成的战报图
2. 按文件名内日期建/复用日期文件夹，备份后将 PNG 移入
3. 每张 PNG 生成一条 B站竖屏视频（1080x1920）+ 封面（顶部截取）
4. BGM 按主播匹配，同一主播多首按顺序轮流使用（状态持久化）
5. 视频时长 = 该曲 txt 中标注的副歌段长度，音画各 1s 渐入渐出

自带自检（无定时任务兜底时尤为重要）:
  · 每次运行写日志到 logs/pipeline_<日期>.log（超 5MB 自动切 .1）
  · 启动自审：根目录待归集 / 日期目录内漏片 / 上次失败待重试 / 已放弃 / 上次是否异常中断
  · 漏片（PNG 有、成片无）会顺带补做，实现自愈
  · 失败写入 .state/failed.json，下次自动重试；连续失败 3 次标记放弃，避免反复空跑
  · 每次运行摘要写 .state/last_run.json（started 无 finished = 异常中断）

用法:
  python scripts/zhanbao_pipeline.py --png <文件名或绝对路径>   # 服务程序调用（推荐）
  python scripts/zhanbao_pipeline.py                          # 扫描全目录，幂等
  python scripts/zhanbao_pipeline.py --audit                  # 只体检，不出片不动文件
  python scripts/zhanbao_pipeline.py --dry-run                # 只看计划，不动文件

并发调用会自动排队串行执行（靠 .state/pipeline.lock），不会重复出片或错乱 BGM 轮转。
退出码：0 = 成功/跳过/放弃，1 = 本次存在失败项。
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

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import paths   # noqa: E402  统一路径解析（跟随服务配置）

#配置
# 目录不再写死：跟随 LiveDataDeck 的 report_dir / animated_report_dir 自动解析。
# 搬走「战报自动发布视频」后只需改服务配置，脚本无需改动。详见 paths.py
_P = paths.media_dirs()
ROOT = _P["root"]
PNG_DIR = _P["png"]
BGM_DIR = _P["bgm"]
OUT_DIR = _P["static_out"]
STATE_DIR = _P["state"]
BACKUP_DIR = _P["static_backup"]
SKIP_DIR = _P["static_skip"]         # 无效场次（如开播即下播）的战报归档
LOG_DIR = _P["logs"]
ROTATION_FILE = STATE_DIR / "bgm_rotation.json"
LOCK_FILE = STATE_DIR / "pipeline.lock"
FAILED_FILE = STATE_DIR / "failed.json"      # 失败台账：文件 -> 失败次数/原因
LAST_RUN_FILE = STATE_DIR / "last_run.json"  # 上次运行记录，用于检测异常中断

LOG_MAX_BYTES = 5 * 1024 * 1024   # 单日日志超 5MB 自动切一份 .1
MAX_RETRIES = 3                   # 同一文件连续失败达到此次数后放弃，避免反复空跑

CANVAS_W, CANVAS_H = 1080, 1920
FPS = 30
FADE = 1.0          # 音画渐入渐出时长
CRF = 20

# 封面：B 站双比例界面里 4:3 只在少数推荐位使用，个人空间/详情页/搜索均为 16:9，
# 因此以 16:9 满幅为设计基准：报告顶部按 16:9 取段铺满画布，画面不留虚化边。
COVER_W, COVER_H = 1280, 720        # 16:9 画布（桌面端/个人空间/搜索按此显示）
COVER_CARD_W, COVER_CARD_H = 896, 672   # 4:3 卡片：落在手机端 4:3 裁切区(960x720)内，四边留 32/24
COVER_CARD_R = 20                   # 卡片圆角半径
COVER_SIDE_FADE = 0.035             # 左右渐隐宽度占比（软化 4:3 取段切断的文字）
COVER_FADE = 0.16                   # 卡片底部渐隐高度占比（避免曲线被硬切）

AUD_EXT = {".flac", ".mp3", ".wav", ".m4a", ".aac", ".ogg"}

# 战报文件名兼容两种规则（服务 1.6.8 起改用 report_ + 紧凑日期 + HHMMSS）：
#   战报_<主播名>_<YYYY-MM-DD>_<HHMM>.png
#   report_<主播名>_<YYYYMMDD>_<HHMMSS>.png
NAME_PREFIX = {"战报", "report"}
CJK_RE = re.compile(r"^[\u4e00-\u9fff]+")
DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")            # 2026-11-30
DATE_C_RE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)")  # 20261130
TIME_RE = re.compile(r"_(\d{6}|\d{4})$")                    # _222135 / _2221

# 战报里的主播显示名 -> BGM 索引键。用于平台显示名与音频文件名前缀不一致的情况。
# 未列出的名字会走「已知主播键做最长前缀匹配」兜底。
PERSON_ALIAS = {
    "心宜不是心仪": "心宜",
}


_LOG_FH = None


def init_log() -> None:
    """打开当日日志文件（追加写）。无定时兜底后，日志是唯一的排查依据。"""
    global _LOG_FH
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        p = LOG_DIR / f"pipeline_{datetime.now().strftime('%Y-%m-%d')}.log"
        try:
            if p.is_file() and p.stat().st_size > LOG_MAX_BYTES:
                p.replace(p.with_suffix(".log.1"))
        except OSError:
            pass
        _LOG_FH = open(p, "a", encoding="utf-8", errors="replace")
    except Exception:
        _LOG_FH = None          # 日志写不了也不能让主流程失败


def log(msg: str) -> None:
    print(msg, flush=True)
    if _LOG_FH is not None:
        try:
            _LOG_FH.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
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


#运行台账 / 自审
def read_json(p: Path) -> dict:
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}
    return {}


def write_json(p: Path, d: dict) -> None:
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"[WARN] 写入 {p.name} 失败: {e}")


def key_of(png: Path) -> str:
    """失败台账的键：相对 PNG 目录的路径，移动前后保持一致。"""
    try:
        return png.relative_to(PNG_DIR).as_posix()
    except ValueError:
        return png.name


def load_failed() -> dict:
    return read_json(FAILED_FILE)


def save_failed(d: dict) -> None:
    write_json(FAILED_FILE, d)


def mark_fail(failed: dict, png: Path, reason: str) -> int:
    k = key_of(png)
    rec = failed.get(k) or {}
    rec["count"] = int(rec.get("count", 0)) + 1
    rec["reason"] = reason
    rec["last"] = datetime.now().isoformat(timespec="seconds")
    failed[k] = rec
    return rec["count"]


def clear_fail(failed: dict, png: Path) -> None:
    failed.pop(key_of(png), None)


def is_abandoned(failed: dict, png: Path) -> bool:
    rec = failed.get(key_of(png)) or {}
    return int(rec.get("count", 0)) >= MAX_RETRIES


def expected_mp4(png: Path, day: str) -> Path:
    person = person_of(png)
    stamp = hhmm_of(png)
    suffix = f"_{stamp}" if stamp else ""
    return OUT_DIR / day / f"{person}_{day}{suffix}.mp4"


def has_video(png: Path, day: str) -> bool:
    out = expected_mp4(png, day)
    try:
        return out.is_file() and out.stat().st_size > 10_000
    except OSError:
        return False


def iter_date_pngs():
    """遍历已归集的战报（日期子目录内），跳过 _dup 副本。"""
    if not PNG_DIR.is_dir():
        return
    for day_dir in sorted(d for d in PNG_DIR.iterdir() if d.is_dir()):
        for png in sorted(day_dir.iterdir()):
            if png.is_file() and png.suffix.lower() == ".png" and "_dup" not in png.stem:
                yield day_dir.name, png


def audit(failed: dict, prev: dict | None = None) -> dict:
    """启动自审：根目录待归集、历史遗漏、失败重试、异常中断。

    prev 必须是「上一次运行」的台账，调用方应在写入本次记录之前读取。
    """
    if prev is None:
        prev = read_json(LAST_RUN_FILE)
    stray = [f for f in sorted(PNG_DIR.iterdir())
             if f.is_file() and f.suffix.lower() == ".png"] if PNG_DIR.is_dir() else []
    missing = [(day, png) for day, png in iter_date_pngs() if not has_video(png, day)]
    abandoned = [k for k, v in failed.items() if int(v.get("count", 0)) >= MAX_RETRIES]
    retry = [k for k in failed if k not in abandoned]
    interrupted = bool(prev.get("started")) and not prev.get("finished")

    log(f"[AUDIT] 根目录待归集 {len(stray)} 张 | 日期目录内遗漏 {len(missing)} 条 | "
        f"待重试失败 {len(retry)} 条 | 已放弃 {len(abandoned)} 条")
    if interrupted:
        log(f"[AUDIT][WARN] 上次运行（{prev.get('started')}）没有结束记录，疑似进程被中断，"
            f"本次将补做其遗留")
    for k in abandoned[:10]:
        log(f"[AUDIT][WARN] 已放弃（连续失败 ≥{MAX_RETRIES} 次）: {k}  <-  {failed[k].get('reason', '')}")
    for day, png in missing[:10]:
        log(f"[AUDIT] 待补做: {day}/{png.name}")

    return {"stray": len(stray), "missing": len(missing),
            "retry": len(retry), "abandoned": len(abandoned), "interrupted": interrupted}


# 输出固定 UTF-8，避免被宿主程序以非 GBK 读取时乱码
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


class PipelineLock:
    """跨进程互斥锁。

    服务程序可能在同一时刻并发触发多次（多张战报同时生成、或重复调用），
    不加锁会导致：轮转状态被两个进程互相覆盖（同一首 BGM 被连用）、
    同一张 PNG 被同时移动、ffmpeg 抢写同一输出文件。
    """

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
                    continue                      # 刚好被释放，立即重试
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


def find_ffmpeg() -> str:
    """优先从 PATH 查找 ffmpeg；Windows 保留旧安装位置作为回退。"""
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = []
    if paths.is_windows():
        candidates.extend([
            Path.home() / "AppData/Local/Programs/Python/Python310/Scripts/ffmpeg.exe",
            Path("C:/ffmpeg/bin/ffmpeg.exe"),
        ])
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    sys.exit("[FATAL] 未找到 ffmpeg")


def probe(ffmpeg: str, path: Path) -> dict:
    """用 ffmpeg -i 解析时长与分辨率（本机无 ffprobe）。"""
    p = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    t = p.stderr or ""
    info = {"duration": 0.0, "width": 0, "height": 0}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", t)
    if m:
        info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", t)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    return info


def parse_ts(tok: str) -> float | None:
    """'48s' / '1m20s' / '1m1s' / '1:20' / '1h2m3s' -> 秒"""
    tok = tok.strip().lower().replace("：", ":")
    if not tok:
        return None
    if ":" in tok:
        try:
            sec = 0.0
            for part in tok.split(":"):
                sec = sec * 60 + float(part)
            return sec
        except ValueError:
            return None
    hits = re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", tok)
    if hits:
        mul = {"h": 3600, "m": 60, "s": 1}
        return sum(float(v) * mul[u] for v, u in hits)
    try:
        return float(tok)
    except ValueError:
        return None


def read_chorus(txt: Path) -> tuple[float, float] | None:
    raw = txt.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return None
    parts = re.split(r"[-~—–至到\s]+", raw, maxsplit=1)
    if len(parts) < 2:
        return None
    a, b = parse_ts(parts[0]), parse_ts(parts[1])
    if a is None or b is None or b <= a:
        return None
    return a, b


def cjk_key(name: str) -> str:
    """取中文前缀作为主播标识：乃琳Queen/乃琳Eileen -> 乃琳"""
    head = name.split(" - ")[0]
    m = CJK_RE.match(head.strip())
    return m.group(0) if m else head.strip()


def resolve_person_key(name: str, bgm_index: dict) -> str:
    """把战报里的主播显示名归一到 BGM 索引键。

    顺序：精确别名 -> 已知主播键的最长前缀匹配 -> 原样返回（触发失败台账）。
    「心宜不是心仪」这类带后缀的显示名由此命中「心宜」的 BGM。
    """
    k = cjk_key(name)
    if k in bgm_index:
        return k
    alias = PERSON_ALIAS.get(k)
    if alias and alias in bgm_index:
        log(f"[INFO] 主播「{name}」按别名归一到 BGM 主播「{alias}」")
        return alias
    hits = [bk for bk in bgm_index if k.startswith(bk)]
    if hits:
        best = max(hits, key=len)
        log(f"[INFO] 主播「{name}」按前缀归一到 BGM 主播「{best}」")
        return best
    return k


def build_bgm_index() -> dict[str, list[dict]]:
    idx: dict[str, list[dict]] = {}
    for f in sorted(BGM_DIR.iterdir()):
        if not f.is_file() or f.suffix.lower() not in AUD_EXT:
            continue
        txt = f.with_suffix(".txt")
        chorus = read_chorus(txt) if txt.is_file() else None
        idx.setdefault(cjk_key(f.stem), []).append(
            {"audio": f, "chorus": chorus, "name": f.stem}
        )
    for items in idx.values():
        items.sort(key=lambda x: x["audio"].name)
    return idx


def load_rotation() -> dict[str, int]:
    if ROTATION_FILE.is_file():
        try:
            return json.loads(ROTATION_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_rotation(state: dict[str, int]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    ROTATION_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def person_of(png: Path) -> str:
    """战报_乃琳Queen_2026-11-29.png / report_乃琳Queen_20261130_222135.png -> 乃琳Queen"""
    parts = png.stem.split("_")
    if len(parts) >= 2 and parts[0].lower() in NAME_PREFIX:
        return parts[1]
    return parts[0]


def short_reason(png: Path, person: str) -> str:
    """场次过短（开播即下播）时返回原因文本，用于跳过出片与投稿。

    时长与阈值由 bili_publisher 统一计算，阈值来自 publish_config.json 的
    min_live_minutes（默认 5 分钟，设为 0 可关闭过滤）。
    """
    try:
        scripts = str(Path(__file__).resolve().parent)
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import bili_publisher as bp
        return bp.short_session(png, person, bp.load_config())
    except Exception as e:
        log(f"[WARN] 场次时长检查失败，按正常流程继续: {type(e).__name__} {e}")
        return ""


def archive_skipped(png: Path, day: str) -> None:
    """把无效场次的战报移入 skipped/<日期>/，保留原件，便于人工复核或手动补做。"""
    try:
        dst_dir = SKIP_DIR / day
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / png.name
        if dst.exists():
            dst = dst_dir / f"{png.stem}_{datetime.now():%H%M%S}{png.suffix}"
        shutil.move(str(png), str(dst))
        log(f"[SKIP] 战报已归档: {dst}")
    except Exception as e:
        log(f"[SKIP][WARN] 归档失败，保留原文件: {type(e).__name__} {e}")


def date_of(png: Path) -> str:
    """从文件名取日期，兼容 2026-11-30 与 20261130；取不到则回退文件修改时间。"""
    m = DATE_RE.search(png.name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    for m in DATE_C_RE.finditer(png.name):
        y, mo, d = m.group(1), m.group(2), m.group(3)
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
            return f"{y}-{mo}-{d}"
    return datetime.fromtimestamp(png.stat().st_mtime).strftime("%Y-%m-%d")


def hhmm_of(png: Path) -> str | None:
    """取场次时间后缀，原样保留（_2221 或 _222135）；无后缀或非法时间返回 None。

    保留秒是必要的：同一主播同一分钟内若产出两份战报，只到分钟会重名，
    后一份会被误判「已出片」而静默跳过。
    """
    m = TIME_RE.search(png.stem)
    if not m:
        return None
    v = m.group(1)
    if 0 <= int(v[:2]) <= 23 and 0 <= int(v[2:4]) <= 59:
        return v
    return None


def locate(raw: str) -> Path | None:
    """解析服务传入的战报定位参数，容错到「只要文件名对就能找到」。

    服务 1.6.8 的 report_hook_cmd 会把 {png} 展开成完整绝对路径，若模板里
    又写了 PNG 目录前缀，就会得到「前缀 + 完整路径」这种叠了两层的错误路径，
    文件本身是存在的。此处按 原样 -> 相对定位 -> 同名兜底 逐级收敛。
    """
    s = (raw or "").strip().strip('"').strip("'").strip()
    if not s:
        return None

    p = Path(s)
    if p.is_file():
        return p

    name = p.name
    # 1) 按文件名在 PNG 根目录 / 日期子目录中查找
    cand = PNG_DIR / name
    if cand.is_file():
        return cand
    hits = [h for h in PNG_DIR.glob(f"*/{name}") if h.is_file()]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        log(f"[WARN] 同名战报存在于多个日期目录，取最新的一个: {[str(h.parent.name) for h in hits]}")
        return max(hits, key=lambda h: h.stat().st_mtime)

    # 2) 逐级去掉前缀再试（应对路径被重复拼接）
    parts = Path(s.replace("\\", "/")).parts
    for i in range(1, len(parts)):
        tail = Path(*parts[i:])
        if tail.is_file():
            return tail
    return None


def build_video(ffmpeg: str, png: Path, bgm: dict, chorus: tuple[float, float],
                out_mp4: Path, out_cover: Path) -> bool:
    info = probe(ffmpeg, png)
    iw, ih = info["width"], info["height"]
    if not iw or not ih:
        log(f"  [ERR] 无法读取图片尺寸: {png.name}")
        return False

    start, end = chorus
    audio_len = probe(ffmpeg, bgm["audio"])["duration"]
    if audio_len and end > audio_len:
        end = max(start + 5.0, audio_len - 0.2)
    dur = round(end - start, 3)
    if dur <= 2.0:
        log(f"  [ERR] 副歌段过短: {dur}s")
        return False

    scaled_h = ih * CANVAS_W / iw
    scroll = scaled_h > CANVAS_H + 1  # 一屏放不下 -> 缓慢下拉
    fade_out_st = max(0.0, dur - FADE)

    vf = [f"[0:v]split=2[bg][fg]",
          # 背景：取顶部 8px 边缘色拉伸铺满，与海报底色无缝衔接（避免整图模糊产生脏色块）
          f"[bg]crop=iw:8:0:0,scale={CANVAS_W}:{CANVAS_H},gblur=sigma=25[bgf]"]
    if scroll:
        vf.append(
            f"[fg]scale={CANVAS_W}:-2:flags=lanczos,"
            f"crop={CANVAS_W}:{CANVAS_H}:0:'(ih-{CANVAS_H})*min(t/{dur:.3f}\\,1)'[fgf]"
        )
    else:
        vf.append(f"[fg]scale={CANVAS_W}:-2:flags=lanczos[fgf]")
    vf.append(
        f"[bgf][fgf]overlay=(W-w)/2:(H-h)/2:shortest=1,"
        f"fade=t=in:st=0:d={FADE},fade=t=out:st={fade_out_st:.3f}:d={FADE},"
        f"fps={FPS},setsar=1,scale=out_range=tv:flags=lanczos,format=yuv420p[vout]"
    )
    vf.append(
        f"[1:a]atrim={start:.3f}:{end:.3f},asetpts=PTS-STARTPTS,"
        f"loudnorm=I=-16:TP=-1.5:LRA=11,"
        f"afade=t=in:st=0:d={FADE},afade=t=out:st={fade_out_st:.3f}:d={FADE},"
        f"atrim=0:{dur:.3f}[aout]"
    )

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-hide_banner", "-y", "-loglevel", "error",
        "-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.3f}", "-i", str(png),
        "-i", str(bgm["audio"]),
        "-filter_complex", ";".join(vf),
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

    # 封面：卡片式构图（见 make_cover），失败不影响成片
    if not make_cover(png, out_cover):
        log("  [WARN] 封面生成失败")

    log(f"  [OK] {out_mp4.name}  {CANVAS_W}x{CANVAS_H}  {dur:.1f}s  "
        f"BGM={bgm['name']}  副歌 {start:.0f}-{end:.0f}s  {'下拉' if scroll else '静态'}")
    return True


def _safe_crop(src, ratio: float, anchor: str = "top"):
    """按目标宽高比裁主体段。anchor=top 取头部（战报），center 取中心（视频帧）。"""
    if src.width / src.height > ratio:            # 偏宽：裁左右
        w = max(1, int(round(src.height * ratio)))
        left = 0 if anchor == "top" else max(0, (src.width - w) // 2)
        return src.crop((left, 0, left + min(w, src.width), src.height))
    h = max(1, int(round(src.width / ratio)))     # 偏高：裁上下
    top = 0 if anchor == "top" else max(0, (src.height - h) // 2)
    return src.crop((0, top, src.width, top + min(h, src.height)))


def _fade_bottom(img, frac: float, Image) -> None:
    """底部渐隐：内容被裁在曲线/表格中部，淡出到底色比硬切自然。"""
    w, h = img.size
    fh = max(1, int(h * frac))
    base = img.crop((0, h - 8, w, h)).resize((1, 1), Image.BOX).getpixel((0, 0))
    grad = Image.linear_gradient("L").resize((w, fh), Image.BILINEAR)
    veil = Image.new("RGB", (w, fh), base[:3])
    img.paste(Image.composite(veil, img.crop((0, h - fh, w, h)), grad), (0, h - fh))


def _fade_sides(img, frac: float, Image, ImageDraw) -> None:
    """左右边缘渐隐：4:3 取段会切掉视频帧两侧的文字，渐隐比硬切看着像故意的。"""
    w, h = img.size
    fw = max(1, int(w * frac))
    mask = Image.new("L", (fw, h), 0)
    d = ImageDraw.Draw(mask)
    for x in range(fw):
        d.line([(x, 0), (x, h)], fill=int(255 * (1 - x / fw)))
    for box, m in (((0, 0, fw, h), mask),
                   ((w - fw, 0, w, h), mask.transpose(Image.FLIP_LEFT_RIGHT))):
        band = img.crop(box)
        base = band.resize((1, 1), Image.BOX).getpixel((0, 0))
        img.paste(Image.composite(Image.new("RGB", band.size, base[:3]), band, m), box[:2])


def _cover_backdrop(card, Image, ImageEnhance, ImageFilter):
    """底纹：把卡片自身放大铺满画布 -> 高斯模糊 -> 压暗，得到「同图虚化」背景。

    这是封面该有的观感：卡片浮在一层被虚化的同一张图上，而不是切一刀的黑边。
    模糊半径给大（34），避免卡片里的文字糊成可辨认的残影；同时压暗到 0.5，
    让主体卡片保持最高对比度。
    """
    scale = COVER_W / card.width
    big = card.resize((COVER_W, max(COVER_H, int(round(card.height * scale)))), Image.LANCZOS)
    top = max(0, (big.height - COVER_H) // 2)
    bg = big.crop((0, top, COVER_W, top + COVER_H))
    bg = bg.filter(ImageFilter.GaussianBlur(34))
    bg = ImageEnhance.Brightness(bg).enhance(0.50)
    return ImageEnhance.Color(bg).enhance(0.85)


def make_cover(png: Path, out: Path) -> bool:
    """生成「16:9 画布 + 4:3 安全区卡片」封面。

    B 站手机端按 4:3 居中裁切，桌面端/个人空间/搜索按 16:9 显示。
    画布固定 1280x720，主体放进居中的 896x672 卡片：手机端 4:3 裁切区为
    960x720，卡片四边各留 32/24 像素，内容不会被切掉。

    两种取段策略（按源图宽高比自动选择）：
      - 竖长图（静态战报）：取顶部 4:3 段，底/左右渐隐收边，内容按比例放大；
      - 横图（动态视频帧，16:9）：整帧等比放入卡片，上下补同色暗带，
        不切掉两侧文字。
    两种都走同一条 `_cover_backdrop` 底纹，保证整批封面观感一致、左右对称。
    """
    try:
        from PIL import Image, ImageDraw, ImageEnhance, ImageFilter
    except ImportError:
        return _make_cover_ffmpeg(png, out)
    try:
        src = Image.open(png).convert("RGB")
    except Exception:
        return False

    if src.width / src.height > 4 / 3 + 0.01:
        # 横图：整帧等比放入，不切内容；上下留白用同帧模糊填充
        body = src.resize((COVER_CARD_W, max(1, round(COVER_CARD_W * src.height / src.width))),
                          Image.LANCZOS)
        if body.height > COVER_CARD_H:
            body = _safe_crop(body, 4 / 3, "center")
        card = Image.new("RGB", (COVER_CARD_W, COVER_CARD_H),
                         body.crop((0, body.height // 3, 4, body.height * 2 // 3))
                         .resize((1, 1), Image.BOX).getpixel((0, 0))[:3])
        card.paste(body, (0, (COVER_CARD_H - body.height) // 2))
    else:
        # 竖长图：取顶部 4:3 段，三边渐隐
        card = _safe_crop(src, 4 / 3, "top").resize((COVER_CARD_W, COVER_CARD_H), Image.LANCZOS)
        _fade_sides(card, COVER_SIDE_FADE, Image, ImageDraw)
        _fade_bottom(card, COVER_FADE, Image)
    bg = _cover_backdrop(card, Image, ImageEnhance, ImageFilter)
    card = card.convert("RGBA")

    # 圆角遮罩（2 倍绘制后缩小，边缘更干净）
    mask = Image.new("L", (COVER_CARD_W * 2, COVER_CARD_H * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, COVER_CARD_W * 2 - 1, COVER_CARD_H * 2 - 1],
        radius=COVER_CARD_R * 2, fill=255)
    card.putalpha(mask.resize((COVER_CARD_W, COVER_CARD_H), Image.LANCZOS))

    x, y = (COVER_W - COVER_CARD_W) // 2, (COVER_H - COVER_CARD_H) // 2
    canvas = bg.convert("RGBA")

    # 投影：卡片下方偏移 10px 的黑色圆角块，重度模糊
    sh = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle(
        [x, y + 10, x + COVER_CARD_W, y + COVER_CARD_H + 10],
        radius=COVER_CARD_R, fill=(0, 0, 0, 150))
    canvas = Image.alpha_composite(canvas, sh.filter(ImageFilter.GaussianBlur(18)))
    canvas.paste(card, (x, y), card)

    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out, quality=92, subsampling=0)
    return True


def _make_cover_ffmpeg(png: Path, out: Path) -> bool:
    """无 PIL 时的降级实现：4:3 主体叠在压暗虚化的 16:9 底纹上（无圆角/投影）。"""
    ffmpeg = find_ffmpeg()
    vf = (
        f"[0:v]crop=iw:trunc(iw*3/4/2)*2:0:0,scale={COVER_CARD_W}:{COVER_CARD_H}:flags=lanczos[fg];"
        f"[0:v]scale={COVER_W}:{COVER_H}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={COVER_W}:{COVER_H},gblur=sigma=25,eq=brightness=-0.12[bg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2:format=auto"
    )
    r = subprocess.run(
        [ffmpeg, "-hide_banner", "-y", "-loglevel", "error", "-i", str(png),
         "-filter_complex", vf, "-frames:v", "1", "-q:v", "2", str(out)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        log(f"  [WARN] 封面降级生成失败: {(r.stderr or '')[-400:]}")
        return False
    return True


def wait_stable(p: Path, timeout: float = 15.0) -> bool:
    """等待文件大小稳定，避免读到服务尚未写完的半张 PNG。"""
    t0, last = time.time(), -1
    while time.time() - t0 < timeout:
        try:
            size = p.stat().st_size
        except OSError:
            time.sleep(0.3)
            continue
        if size == last and size > 0:
            return True
        last = size
        time.sleep(0.6)
    return False


def process_one(ffmpeg: str, png: Path, day: str, bgm_index: dict,
                rotation: dict[str, int], dry_run: bool) -> tuple[str, str, str]:
    """对单张战报出片。返回 (状态, 主播名, 失败原因)，状态取 ok / skip / fail。"""
    person = person_of(png)
    key = resolve_person_key(person, bgm_index)
    stamp = hhmm_of(png)
    suffix = f"_{stamp}" if stamp else ""          # 同日多场靠 HHMM 区分
    out_mp4 = OUT_DIR / day / f"{person}_{day}{suffix}.mp4"
    out_cover = OUT_DIR / day / f"{person}_{day}{suffix}_封面.jpg"
    if out_mp4.is_file() and out_mp4.stat().st_size > 10_000:
        log(f"[SKIP] 已存在成片: {out_mp4.name}")
        return "skip", person, ""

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

    log(f"[MAKE] {png.name} | 主播={person} | 场次={stamp or '无'} | "
        f"BGM[{i + 1}/{len(songs)}]={song['name']}")
    if dry_run:
        log(f"  (dry) 目标 {out_mp4.name}，副歌 {song['chorus']}")
        return "ok", person, ""
    if build_video(ffmpeg, png, song, song["chorus"], out_mp4, out_cover):
        rotation[key] = i + 1
        save_rotation(rotation)
        return "ok", person, ""
    return "fail", person, "ffmpeg 渲染失败"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析静态流水线参数，入口与 dry-run 保护共用同一结果。"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="强制处理被过滤的场次（如开播即下播的短场）")
    ap.add_argument("--png", default=None,
                    help="只处理指定战报（绝对路径，或 PNG 目录下的文件名）；省略则扫描全目录")
    ap.add_argument("--audit", action="store_true",
                    help="只做自审与日志检查，不出片、不动文件")
    return ap.parse_args(argv)


def _run(args: argparse.Namespace | None = None) -> None:
    t0 = time.time()
    if args is None:
        args = _parse_args()

    ffmpeg = find_ffmpeg()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log(f"===== 战报流水线 {stamp} {'(DRY-RUN)' if args.dry_run else ''} "
        f"pid={os.getpid()} mode={'single' if args.png else 'scan'} =====")
    log(f"[PATHS] {paths.describe()}")

    rec = {"started": datetime.now().isoformat(timespec="seconds"), "finished": None,
           "pid": os.getpid(), "mode": "single" if args.png else "scan",
           "dry_run": bool(args.dry_run), "moved": 0, "made": 0,
           "skipped": 0, "failed": 0, "abandoned": 0, "items": []}
    prev = read_json(LAST_RUN_FILE)     # 必须在写入本次记录之前读取，否则会把自己当成"上次运行"
    failed = load_failed()

    def finish(code: int) -> None:
        if not args.dry_run:
            # 清理失效的失败记录（对应 PNG 已被人工删除）
            for k in list(failed):
                if not (PNG_DIR / k).is_file():
                    failed.pop(k, None)
            save_failed(failed)
        rec["finished"] = datetime.now().isoformat(timespec="seconds")
        rec["elapsed"] = round(time.time() - t0, 1)
        if not args.dry_run:
            write_json(LAST_RUN_FILE, rec)
        log(f"[SUMMARY] 归集 {rec['moved']} 张 | 出片 {rec['made']} 条 | 跳过 {rec['skipped']} 条 | "
            f"失败 {rec['failed']} 条 | 放弃跳过 {rec['abandoned']} 条 | "
            f"耗时 {rec['elapsed']}s | 退出码 {code}")
        close_log()
        sys.exit(code)

    if not PNG_DIR.is_dir():
        log(f"[FATAL] PNG 目录不存在: {PNG_DIR}")
        finish(1)

    # ---- 0. 自审：漏片 / 上次失败 / 异常中断 ----
    st = audit(failed, prev)
    if st["interrupted"]:
        rec["items"].append({"state": "warn", "reason": "上次运行异常中断"})

    if args.audit:
        for day, png in [(d, p) for d, p in iter_date_pngs() if not has_video(p, d)]:
            log(f"[AUDIT] 遗漏: {day}/{png.name}  (应有 {expected_mp4(png, day).name})")
        log(f"[AUDIT] 上次运行记录: {prev.get('started')} -> {prev.get('finished') or '未结束'}")
        log(f"[AUDIT] 日志文件: {LOG_DIR / ('pipeline_' + datetime.now().strftime('%Y-%m-%d') + '.log')}")
        close_log()
        sys.exit(0)

    # 自审完成，正式登记本次运行；dry-run 只演练，不留下运行状态。
    if not args.dry_run:
        write_json(LAST_RUN_FILE, rec)

    # ---- 1. 归集：根目录 PNG -> 日期文件夹（--png 单文件模式跳过，由 2A 处理该文件）----
    pending = [] if args.png else [f for f in sorted(PNG_DIR.iterdir())
                                   if f.is_file() and f.suffix.lower() == ".png"]
    for png in pending:
        # 服务程序可能在文件刚写完时就调用，此处等待大小稳定而不是跳过，
        # 避免"只调用一次、文件被永久漏掉"（已无定时任务兜底）。
        if not args.dry_run and not wait_stable(png):
            log(f"[WARN] {png.name} 15s 内大小未稳定，仍按当前内容处理")
        day = date_of(png)
        target_dir = PNG_DIR / day
        target = target_dir / png.name
        if target.exists():
            target = target_dir / f"{png.stem}_dup{png.suffix}"
        log(f"[MOVE] {png.name} -> {day}/")
        if not args.dry_run:
            target_dir.mkdir(parents=True, exist_ok=True)
            bak = BACKUP_DIR / day
            bak.mkdir(parents=True, exist_ok=True)
            shutil.copy2(png, bak / png.name)
            shutil.move(str(png), str(target))
        rec["moved"] += 1

    # ---- 2. 出片：日期文件夹内所有未出片的 PNG ----
    bgm_index = build_bgm_index()
    if not bgm_index:
        log(f"[FATAL] BGM 目录无可用音频: {BGM_DIR}")
        finish(1)
    rotation = load_rotation()

    def publish_after_make(png: Path, person: str, day: str, rec: dict) -> None:
        """出片成功后触发 B站投稿（可选，失败不影响出片主流程）。"""
        publisher = Path(__file__).resolve().parent / "bili_publisher.py"
        if not publisher.is_file():
            return
        try:
            cfg = json.loads(paths.publish_config_file().read_text(encoding="utf-8"))
            if not cfg.get("enabled", False):
                log("[PUBLISH] 投稿功能已关闭（publish_config.json enabled=false）")
                return
        except Exception as e:
            log(f"[PUBLISH][WARN] 读取投稿配置失败，跳过投稿: {e}")
            return
        stamp = hhmm_of(png)
        suffix = f"_{stamp}" if stamp else ""
        mp4 = OUT_DIR / day / f"{person}_{day}{suffix}.mp4"
        if not mp4.is_file():
            log(f"[PUBLISH][WARN] 成片不存在，跳过投稿: {mp4.name}")
            return
        log(f"[PUBLISH] 出片完成，触发投稿: {mp4.name}")
        t0 = time.time()
        try:
            r = subprocess.run(
                [sys.executable, str(publisher), "--mp4", str(mp4)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=4200,
            )
            for line in (r.stdout or "").splitlines():
                log(f"  {line}")
            if r.returncode == 3:
                log("[PUBLISH][DEFER] 触发B站投稿频率限制，稿件已出片待补发（冷却期内不再重试）")
                rec["items"].append({"file": key_of(png), "person": person,
                                     "state": "publish_limited",
                                     "reason": "B站投稿频率限制，待补发"})
            elif r.returncode == 4:
                log("[PUBLISH][DEFER] 与上一条投稿间隔不足，已入队，稍后自动补投")
                rec["items"].append({"file": key_of(png), "person": person,
                                     "state": "publish_queued",
                                     "reason": "投稿间隔不足，已入队"})
            elif r.returncode != 0:
                log(f"[PUBLISH][FAIL] 投稿失败（退出码 {r.returncode}）: {(r.stderr or '')[-600:]}")
                rec["items"].append({"file": key_of(png), "person": person,
                                     "state": "publish_fail", "reason": "投稿失败"})
            else:
                log(f"[PUBLISH] 投稿完成，耗时 {time.time()-t0:.0f}s")
        except Exception as e:
            log(f"[PUBLISH][FAIL] 投稿异常: {type(e).__name__} {e}")

    def handle(png: Path, day: str, explicit: bool) -> None:
        """统一处理入口：记账 + 失败台账维护。"""
        if is_abandoned(failed, png):
            if not explicit:
                log(f"[SKIP] 已放弃（连续失败 {failed[key_of(png)]['count']} 次）: {png.name}")
                rec["abandoned"] += 1
                return
            log(f"[AUDIT][WARN] 该文件已放弃 {failed[key_of(png)]['count']} 次，"
                f"仍按显式请求重试一次: {png.name}")
        person = person_of(png)
        why = short_reason(png, person)
        if why:
            if args.force:
                log(f"[AUDIT][WARN] {why}，按 --force 仍执行: {png.name}")
            else:
                log(f"[SKIP] {why}，不生成稿件: {png.name}")
                if not args.dry_run:
                    archive_skipped(png, day)
                rec["skipped"] += 1
                clear_fail(failed, png)
                if not args.dry_run:
                    save_failed(failed)
                rec["items"].append({"file": key_of(png), "person": person,
                                     "state": "skip_short", "reason": why})
                return
        state, person, reason = process_one(ffmpeg, png, day, bgm_index, rotation, args.dry_run)
        if state == "ok":
            rec["made"] += 1
            clear_fail(failed, png)
            if not args.dry_run:
                publish_after_make(png, person, day, rec)
            else:
                log("[DRY] 不触发投稿，也不登记 published")
        elif state == "skip":
            rec["skipped"] += 1
            clear_fail(failed, png)
        else:
            rec["failed"] += 1
            n = mark_fail(failed, png, reason)
            log(f"[FAIL] {png.name} 第 {n} 次失败：{reason}"
                + (f"（累计 {MAX_RETRIES} 次，下次不再自动重试）" if n >= MAX_RETRIES else "（下次运行自动重试）"))
        if not args.dry_run:
            save_failed(failed)
        rec["items"].append({"file": key_of(png), "person": person,
                             "state": state, "reason": reason})

    # ---- 2A. 单文件模式（服务程序调用时推荐，精准且不受静默期影响）----
    if args.png:
        p = locate(args.png)
        if p is None:
            log(f"[FATAL] 指定的战报不存在（原始参数: {args.png}）")
            finish(1)
        raw = Path(str(args.png).replace("\\", "/"))
        if raw.name != p.name:
            log(f"[WARN] 传入参数末段({raw.name})与实际文件({p.name})不一致，已按文件名纠正: {p}")
        elif raw.is_absolute() and str(args.png).replace("/", "\\").lower() != str(p).lower():
            log(f"[INFO] 传入路径无法直接访问（服务侧占位符展开时可能重复拼接目录），已按文件名定位到: {p}")
        day = date_of(p)
        if not args.dry_run and not wait_stable(p):
            log(f"[WARN] {p.name} 15s 内大小未稳定，仍按当前内容处理")
        if p.parent.resolve() == PNG_DIR.resolve():      # 尚未归集，先归集
            tgt = PNG_DIR / day / p.name
            log(f"[MOVE] {p.name} -> {day}/")
            if not args.dry_run:
                (PNG_DIR / day).mkdir(parents=True, exist_ok=True)
                (BACKUP_DIR / day).mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, BACKUP_DIR / day / p.name)
                shutil.move(str(p), str(tgt))
            p = tgt
            rec["moved"] = 1
        handle(p, day, explicit=True)
        finish(1 if rec["failed"] else 0)

    # ---- 2B. 全目录扫描模式（包含自审发现的遗漏项，顺带补做）----
    for day, png in list(iter_date_pngs()):
        handle(png, day, explicit=False)

    finish(1 if rec["failed"] else 0)


def drain_publish_queue() -> None:
    """排空到期的待投稿件（间隔不足时排队的那部分）。失败不影响出片主流程。"""
    q = STATE_DIR / "publish_queue.json"
    publisher = Path(__file__).resolve().parent / "bili_publisher.py"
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


def main(argv: list[str] | None = None) -> None:
    """入口：串行化执行，避免服务程序并发调用时互相踩踏。"""
    args = _parse_args(argv)
    init_log()
    try:
        if not args.dry_run:
            drain_publish_queue()
        with PipelineLock(LOCK_FILE):
            _run(args)
    finally:
        close_log()


if __name__ == "__main__":
    main()
