"""ffmpeg 外部命令检测、秒切候选片段与烧录弹幕字幕导出。

ffmpeg 不随程序内置：PATH 中检测到才启用秒切/烧录；检测不到时 UI 降级为
仅展示 VLC/ffplay 跳转命令与手动命令行。烧录弹幕版 MP4 仅由用户显式触发。
"""
from __future__ import annotations

import functools
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .startup import no_window_kwargs

_log = logging.getLogger("ldd.media")


@functools.lru_cache(maxsize=1)
def find_ffmpeg() -> dict | None:
    """检测 PATH 中的 ffmpeg，返回 {path, version}；未安装返回 None。进程内缓存。"""
    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    try:
        # Windows 下若 ffmpeg 为 .bat 之类需 shell=False；which 命中的均为可直接执行体
        p = subprocess.run([exe, "-version"], capture_output=True,
                           timeout=8, text=True, errors="replace", **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return {"path": exe, "version": ""}
    first = (p.stdout or p.stderr or "").splitlines()
    version = ""
    if first:
        m = re.search(r"ffmpeg version (\S+)", first[0])
        version = m.group(1) if m else first[0][:40]
    return {"path": exe, "version": version}


def make_preview(src: Path, dst: Path, start_sec: float,
                 duration_sec: float) -> dict:
    """把 FLV 分段的一段转封装成浏览器可播的 MP4，供高能窗口页内预览。

    先走输入定位 + 流拷贝：不重新编码，通常几秒完成，但起点会落在请求时刻
    之前最近的关键帧，成片因此可能比请求时长略长（前端用时长差补偿时间轴）。
    流拷贝失败（编码与 MP4 不兼容）再回退 H.264 重编码，保证预览仍能打开。

    参数：src 为场次分段，dst 为临时预览文件，start_sec/duration_sec 为段内秒。
    返回 {file, size}；源文件缺失抛 FileNotFoundError，ffmpeg 缺失或失败抛 RuntimeError。
    超过 300 秒的区间由调用方截断，这里只负责转封装。
    """
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("未检测到 ffmpeg：请安装 ffmpeg 并加入 PATH 后重试")
    if not src.is_file():
        raise FileNotFoundError(f"分段文件不存在：{src.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.stem + ".part" + dst.suffix)

    base = [
        ff["path"], "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, start_sec):.2f}",
        "-i", str(src),
        "-t", f"{max(1.0, duration_sec):.2f}",
        "-map", "0:v:0", "-map", "0:a:0?",
    ]
    copy_cmd = base + [
        "-c", "copy", "-avoid_negative_ts", "make_zero",
        "-movflags", "+faststart", str(tmp),
    ]
    try:
        p = subprocess.run(copy_cmd, capture_output=True, timeout=120,
                           text=True, errors="replace", **no_window_kwargs())
        if p.returncode != 0:
            # 源编码不被 MP4 接受时退到低码率重编码；预览优先「能播」而非画质
            reenc_cmd = base + [
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart", str(tmp),
            ]
            p = subprocess.run(reenc_cmd, capture_output=True, timeout=300,
                               text=True, errors="replace", **no_window_kwargs())
    except subprocess.TimeoutExpired as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg 预览转码超时") from e
    if p.returncode != 0:
        tmp.unlink(missing_ok=True)
        tail = (p.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("ffmpeg 预览转封装失败：" + " / ".join(tail)[:200])
    try:
        tmp.replace(dst)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    size = dst.stat().st_size if dst.exists() else 0
    return {"file": dst.name, "size": size}


def cut_clip(src: Path, dst: Path, start_sec: float,
             duration_sec: float) -> dict:
    """-ss 前置 + -c copy 秒切（关键帧对齐，起止可能有 1-3s 偏差，候选素材足够）。"""
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("未检测到 ffmpeg：请安装 ffmpeg 并加入 PATH 后重试")
    if not src.is_file():
        raise FileNotFoundError(f"分段文件不存在：{src.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ff["path"], "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, start_sec):.2f}",
        "-i", str(src),
        "-t", f"{max(1.0, duration_sec):.2f}",
        "-c", "copy", "-avoid_negative_ts", "make_zero",
        str(dst),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=180,
                           text=True, errors="replace", **no_window_kwargs())
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("ffmpeg 执行超时（180s）") from e
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("ffmpeg 失败：" + " / ".join(tail)[:200])
    size = dst.stat().st_size if dst.exists() else 0
    return {"file": dst.name, "size": size,
            "cmd": " ".join(_quote(c) for c in cmd)}


def player_commands(ffmpeg: dict | None, video_path: Path,
                    start_sec: float, duration_sec: float,
                    ass_path: Path | None = None) -> dict:
    """生成可复制的本地播放/切片命令（浏览器无法直接拉起本机播放器）。

    ass_path 存在时显式附加字幕参数：VLC 用 --sub-file，ffplay 用 ass 滤镜
    （Windows 盘符冒号按 ffmpeg filtergraph 规则转义），粘贴执行即带弹幕。
    """
    p = str(video_path)
    vlc = f'vlc --start-time={max(0, int(start_sec))}'
    ffplay = f'ffplay -ss {max(0, int(start_sec))} -t {int(duration_sec)}'
    if ass_path:
        vlc += f' --sub-file="{ass_path}"'
        ffplay += f' -vf "ass=\'{_filter_path(ass_path)}\'"'
    vlc += f' "{p}"'
    ffplay += f' "{p}"'
    return {
        "vlc": vlc,
        "ffplay": ffplay,
        "ffmpeg_copy": (
            f'ffmpeg -ss {max(0, int(start_sec))} -i "{p}" '
            f'-t {int(duration_sec)} -c copy "clip_{int(start_sec)}.flv"'
        ) if ffmpeg else None,
        "tip": ("已安装 VLC 或 ffplay 时，复制后在本机终端粘贴执行即可从该时刻开始播放；"
                "本场字幕会自动加载。"
                if ass_path else
                "已安装 VLC 或 ffplay 时，复制后在本机终端粘贴执行即可从该时刻开始播放。"),
    }


def _filter_path(p: Path) -> str:
    """ffmpeg filtergraph 滤镜参数里的路径转义：\\ → /、: → \\:、' → \\'。"""
    return (str(p).replace("\\", "/")
            .replace(":", "\\:").replace("'", "\\'"))


_ASS_TIME_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})\.(\d{1,2})$")


def _ass_time_to_sec(s: str) -> float | None:
    """ASS 时间戳 H:MM:SS.cc → 秒；格式不符返回 None。"""
    m = _ASS_TIME_RE.match(s.strip())
    if not m:
        return None
    h, mi, se, cs = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + se + cs / 100


def _sec_to_ass_time(t: float) -> str:
    """秒 → ASS 时间戳 H:MM:SS.cc（负值按 0 处理，厘秒进位截到 99）。"""
    t = max(0.0, t)
    h = int(t // 3600)
    mi = int(t % 3600 // 60)
    se = int(t % 60)
    cs = int(round((t - int(t)) * 100))
    if cs >= 100:
        cs = 99  # 避免进位越界，1cs 误差可忽略
    return f"{h}:{mi:02d}:{se:02d}.{cs:02d}"


_ASS_MOVE_RE = re.compile(
    r"\\move\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,"
    r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)")


def _shift_move_start(text: str, ratio: float) -> str:
    """把滚动弹幕的起点移到切点时刻所在位置，终点与其余文本保持不变。

    只处理不带 t1/t2 的四参数 \\move；带额外计时参数或坐标非法时不动，
    避免误解 ASS 的相对运动时间。
    """
    m = _ASS_MOVE_RE.search(text)
    if not m:
        return text
    try:
        x1, y1, x2, y2 = (float(v) for v in m.groups())
    except ValueError:
        return text
    x = x1 + (x2 - x1) * ratio
    y = y1 + (y2 - y1) * ratio
    replacement = f"\\move({x:.1f},{y:.1f},{m.group(3)},{m.group(4)})"
    return text[:m.start()] + replacement + text[m.end():]


def shift_ass(src: Path, dst: Path, offset: float) -> None:
    """把场次级时间轴的 ASS 平移为分段级（新时间 = 原时间 - offset）。

    整行（End 早于 offset）的 Dialogue 丢弃；offset <= 0 直接复制。跨越 offset
    的滚动弹幕还要重算 \\move 起点，否则 Start 截到 0 后会从画面右侧重新入场。
    用于第 N 段烧录和片段输入定位时与源视频的时间轴对齐。
    """
    if offset <= 0:
        shutil.copyfile(src, dst)
        return

    out: list[str] = []
    with src.open("r", encoding="utf-8") as f:
        for line in f:
            if not line.startswith("Dialogue:"):
                out.append(line)
                continue
            # Dialogue: Layer,Start,End,Style,...  （Start/End 为 H:MM:SS.cc）
            try:
                fields = line.rstrip("\n").split(",", 9)
                old_start = _ass_time_to_sec(fields[1])
                old_end = _ass_time_to_sec(fields[2])
            except (IndexError, ValueError):
                out.append(line)
                continue
            if old_start is None or old_end is None:
                if old_start is None and old_end is None:
                    out.append(line)
                continue
            new_end = old_end - offset
            if new_end <= 0:
                continue
            new_start = old_start - offset
            text = fields[9]
            if new_start < 0 and old_end > old_start:
                ratio = (offset - old_start) / (old_end - old_start)
                text = _shift_move_start(text, ratio)
            fields[1] = _sec_to_ass_time(max(0.0, new_start))
            fields[2] = _sec_to_ass_time(new_end)
            fields[9] = text
            out.append(",".join(fields) + "\n")
    dst.write_text("".join(out), encoding="utf-8")


_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")

# Video: h264 (High), yuv420p(...), 1920x1080 [SAR 1:1 DAR 16:9], ...
_DIMS_RE = re.compile(r"Video:.*?(\d{3,5})x(\d{3,5})(?:[\s,\[]|$)")


def probe_dims(ffmpeg: dict, path: Path) -> tuple[int, int] | None:
    """用 ffmpeg -i 的 stderr 解析视频分辨率（FLV 头部探测失败时的兜底）。

    ffmpeg -i 无输出文件必然报错退出，但 stderr 会打印流信息，解析 Video 行的 WxH；
    失败返回 None。
    """
    try:
        p = subprocess.run(
            [ffmpeg["path"], "-hide_banner", "-i", str(path)],
            capture_output=True, timeout=30, text=True,
            encoding="utf-8", errors="replace", **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    m = _DIMS_RE.search(p.stderr or "")
    if not m:
        return None
    try:
        w, h = int(m.group(1)), int(m.group(2))
    except ValueError:
        return None
    if 160 <= w <= 7680 and 160 <= h <= 4320:
        return w, h
    return None


def probe_duration(ffmpeg: dict, path: Path) -> float | None:
    """用 ffmpeg -i 的 stderr 解析媒体时长（本机无 ffprobe 时的替代方案）。

    ffmpeg -i 无输出文件必然报错退出，但 stderr 会打印输入信息，解析其中的
    Duration 行；失败返回 None。
    """
    try:
        p = subprocess.run(
            [ffmpeg["path"], "-hide_banner", "-i", str(path)],
            capture_output=True, timeout=30, text=True,
            encoding="utf-8", errors="replace", **no_window_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None
    m = _DUR_RE.search(p.stderr or "")
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mi * 60 + s


def burn_subtitle(ffmpeg: dict, src: Path, ass_path: Path, dst: Path,
                  duration_hint: float | None = None,
                  progress_cb=None, start_sec: float | None = None,
                  duration_sec: float | None = None,
                  fonts_dir: Path | str | None = None) -> dict:
    """ffmpeg 把 ASS 弹幕字幕烧录进视频，输出 MP4（H.264 重编码、音频流拷贝）。

    -vf ass 滤镜路径按 filtergraph 规则转义；-progress pipe:1 流式输出进度，
    duration_hint 已知时回调 progress_cb(0~100)。失败抛 RuntimeError（带 stderr 尾部）。
    start_sec / duration_sec 给出时只处理源视频中的这一段：-ss 前置输入定位，
    重编码后时间戳从 0 起算，配合已平移的字幕即可对齐片段。
    """
    font_stage = None
    if fonts_dir is None:
        try:
            from .danmaku_style import get_store
            from .fonts import resolve_font_path

            source = resolve_font_path(get_store().style.font_file,
                                       default_noto=False)
            if source is not None and source.is_file():
                font_stage = Path(tempfile.mkdtemp(prefix="ldd-ass-font-"))
                staged = font_stage / source.name
                try:
                    os.link(source, staged)
                except OSError:
                    shutil.copy2(source, staged)
                fonts_dir = font_stage
        except Exception as exc:
            # 可选字体准备失败时仍允许 ffmpeg 按系统字体烧录。
            _log.warning("弹幕字体目录准备失败，改用系统字体：%s", type(exc).__name__)
            fonts_dir = None
    vf = f"ass='{_filter_path(ass_path)}'"
    if fonts_dir is not None and str(fonts_dir).strip():
        directory = Path(fonts_dir)
        if directory.is_dir():
            vf += f":fontsdir='{_filter_path(directory)}'"
    cmd = [
        ffmpeg["path"], "-y", "-hide_banner", "-loglevel", "error",
        "-progress", "pipe:1", "-nostats",
    ]
    if start_sec is not None:
        cmd += ["-ss", f"{max(0.0, start_sec):.3f}"]
    cmd += ["-i", str(src)]
    if duration_sec is not None:
        cmd += ["-t", f"{max(0.1, duration_sec):.3f}"]
    cmd += [
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(dst),
    ]
    try:
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding="utf-8", errors="replace",
                                 **no_window_kwargs())
        except OSError as e:
            raise RuntimeError(f"ffmpeg 启动失败：{e}") from e
        assert p.stdout is not None
        for line in p.stdout:
            line = line.strip()
            # 只认无歧义的 out_time=HH:MM:SS.ffffff（out_time_ms 字段名实为微秒的历史坑，不用）
            if not (progress_cb and duration_hint
                    and line.startswith("out_time=")):
                continue
            val = line.partition("=")[2]
            neg = val.startswith("-")
            if neg:
                val = val[1:]
            parts = val.split(":")
            if len(parts) != 3:
                continue
            try:
                sec = (int(parts[0]) * 3600 + int(parts[1]) * 60
                       + float(parts[2]))
            except ValueError:
                continue
            if neg:
                sec = -sec
            pct = min(100, int(max(0.0, sec) / duration_hint * 100))
            progress_cb(max(0, pct))
        p.wait()
        if p.returncode != 0:
            tail = (p.stderr.read() or "").strip().splitlines()[-3:] if p.stderr else []
            raise RuntimeError("ffmpeg 烧录失败：" + " / ".join(tail)[:300])
        size = dst.stat().st_size if dst.exists() else 0
        if progress_cb:
            progress_cb(100)
        return {"file": dst.name, "size": size}
    finally:
        if font_stage is not None:
            shutil.rmtree(font_stage, ignore_errors=True)


def _quote(s: str) -> str:
    """带空格的参数补上双引号，让回显的命令行可直接粘贴执行。"""
    return f'"{s}"' if " " in s else s
