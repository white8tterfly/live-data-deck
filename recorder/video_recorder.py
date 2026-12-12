"""直播视频直录：HTTP-FLV 流式落盘（零转码、零新依赖）。

与弹幕录制解耦的独立协程，产物落在 data/video/<vup>/：
  live_YYYYMMDD_HHMM.flv        首段纯净 FLV（剪辑用，不烧弹幕）
  live_YYYYMMDD_HHMM.pNN.flv   断线重连后的分段（时间戳不连续，B 档再 concat）
  live_YYYYMMDD_HHMM.meta.json 场次元数据（分段/时间戳/画质，文件管理与高能对齐用）
  live_YYYYMMDD_HHMM.ass        旁挂弹幕字幕（场次结束时由本场 jsonl 生成）

生产策略（沿用弹幕链路已验证的思路）：
- 开关双层：settings.video_enabled（全局，任务快照）+ rt.record_video（房间级，可动态切换）
- CDN url_info 多节点轮换；碎段（<5s）丢弃；全部节点快败则退避后重新拉 play info
- 磁盘剩余低于阈值自动停录并告警，冷却后复检
- 显式区分 CancelledError（用户停录/任务结束，保留文件）与流异常（自动重连）
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import httpx

from . import flv_meta, media, protocol as P
from .config import VIDEO_QN_LABELS, Settings
from .events import EventBus
from .filters import title_allowed
from .models import RoomRuntime
from .session import LiveRoomSession

CONNECT_TIMEOUT = 15
READ_TIMEOUT = 30            # FLV 持续有数据流；30s 无字节视为僵死，重连
CHUNK_BYTES = 64 * 1024
MIN_SEG_SEC = 5              # 短于 5s 的分段视为碎段丢弃
DISK_CHECK_BYTES = 8 * 1024 * 1024
DISK_RETRY_SEC = 300
PLAY_RETRY_SEC = 20
RECONNECT_BASE = 2
RECONNECT_CAP = 30

AUTO_CLIP_WINDOW_SEC = 60    # 自动切片沿用高能时间轴的 60s 统计窗口
AUTO_CLIP_TOP_N = 8          # 每场最多自动切出的高能窗口数
AUTO_CLIP_MAX_SEC = 900      # 单个切片时长上限，与手动切片接口一致

FLV_MAGIC = b"FLV\x01"

# 自动切片后台任务集合：持有引用防止被事件循环回收
_bg_clips: set[asyncio.Task] = set()
AUTO_CLIP_DRAIN_TIMEOUT_SEC = 1800


class DiskLowError(RuntimeError):
    """磁盘剩余空间低于阈值。"""


# 场次元数据

def meta_path_for(out_dir: Path, base: str) -> Path:
    """场次 base 名（如 live_20260101_1200）对应的元数据文件路径。"""
    return out_dir / f"{base}.meta.json"


def write_meta(meta: dict, path: Path) -> None:
    """原子写元数据：先写 .tmp 再 replace，避免读取方读到半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)


def load_meta(path: Path) -> dict | None:
    """读元数据；文件缺失或损坏（含写入中的 .tmp）一律返回 None。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _free_gb(path: Path) -> float:
    """磁盘剩余空间（GB）；查询失败返回一个大数，视作空间充足而不误停。"""
    try:
        return shutil.disk_usage(path).free / (1024 ** 3)
    except OSError:
        return 9999.0


def _eff_video_qn(rt: RoomRuntime, settings: Settings) -> int:
    """房间覆盖画质（None=跟随全局）；下次取流时读取，切换自然在重连生效。"""
    return settings.video_qn if rt.ov_video_qn is None else rt.ov_video_qn


def _eff_auto_analyze(rt: RoomRuntime, settings: Settings) -> bool:
    """房间覆盖的 AI 自动解读开关（None=跟随全局）。"""
    if rt.ov_llm_auto_analyze is None:
        return settings.llm_auto_analyze
    return rt.ov_llm_auto_analyze


# 协程入口

async def video_supervise(rt: RoomRuntime, session: LiveRoomSession,
                          settings: Settings, bus: EventBus,
                          global_on: Callable[[], bool] | None = None,
                          title_keywords: Callable[[], str] | None = None,
                          settings_provider: Callable[[], Settings] | None = None
                          ) -> None:
    """视频录制监督协程：等开关齐备→等开播→录一场→下播收尾，循环至任务被取消。

    全局开关经 global_on() 实时读取（设置页切换无需重启任务）；房间开关
    rt.record_video 同样可运行中动态切换。两个开关都打开且主播正在直播时，
    最迟 2s 内起录；未开播则零额外请求地等待，开播后自动起录。
    title_keywords() 返回标题关键词原文，未命中的场次与未开播一样等待，
    不取流不落盘；已开始的场次中途改标题不受影响。
    """
    if global_on is None:  # 未提供实时读取时回退任务快照语义
        global_on = lambda: settings.video_enabled

    def _title_ok() -> bool:
        raw = (title_keywords() if title_keywords is not None
               else settings.title_include_keywords)
        return title_allowed(session.title, raw)

    poll_sec = max(10, settings.offline_poll_sec)
    try:
        while True:
            # 门控 1：等两个开关齐备（纯本地状态，睡眠零网络请求）
            while not rt.record_video or not global_on():
                await asyncio.sleep(2)
            # 门控 2：开关齐备后才轮询开播状态（避免未开视频的房间白白发请求）；
            # 已开播但标题未命中关键词时同样等待，命中后才取流
            while session.live_status != 1 or not _title_ok():
                await asyncio.sleep(poll_sec)
                try:
                    await asyncio.to_thread(session.refresh_info)
                except Exception:
                    pass  # 查询失败保守保持原状态
                if not rt.record_video or not global_on():
                    break  # 等待开播期间开关被关：回到门控 1 重新等
            else:
                # live_status==1（含任务启动时主播已在播、运行中才打开开关）：立即起录
                ended = await _run_one_session(rt, session, settings, bus)
                # 正常下播：自动切片以后台任务执行，不阻塞后续开播检测
                if ended and ended.get("reason") == "live_end":
                    # 切片常在下播后才配置；用最新已保存设置，避免录制启动快照吞掉开关变更
                    clip_settings = (settings_provider() if settings_provider
                                     else settings)
                    _schedule_auto_clip(rt, clip_settings, bus, ended)
                    # AI 自动解读按原有开关独立触发（支持房间级覆盖）
                    if (_eff_auto_analyze(rt, settings)
                            and settings.llm_ready()):
                        await _auto_analyze_session(rt, settings, bus, ended)
    except asyncio.CancelledError:
        bus.log("info", f"[{rt.vup}] 视频录制协程已停止", rt.room_id)
        raise


async def _auto_analyze_session(rt: RoomRuntime, settings: Settings,
                                bus: EventBus, ended: dict) -> None:
    """场次正常结束后的 AI 自动解读（整体限时 4 分钟，结果旁挂 ai.json）。"""
    # 延迟导入：LLM 是可选增强层，导入失败不应影响录制主链路
    from recorder import highlights as highlights_mod
    from recorder import llm_analyze as llm_mod

    base = ended["base"]
    out_dir = settings.video_path() / rt.vup
    meta = load_meta(meta_path_for(out_dir, base))
    if not meta:
        return
    jsonl = settings.records_dir / rt.vup / str(ended.get("jsonl") or "")
    if not jsonl.is_file():
        return
    ai_path = out_dir / f"{base}.ai.json"
    bus.log("info",
            f"[{rt.vup}] 🤖 场次已结束，开始 AI 自动解读"
            f"（{settings.llm_mode} 档 / {settings.llm_model}）",
            rt.room_id)
    try:
        rule = await asyncio.to_thread(
            highlights_mod.detect_highlights, jsonl, meta, 60, 8)
        await asyncio.wait_for(
            llm_mod.analyze_session(
                settings=settings, jsonl_path=jsonl, meta=meta,
                rule_result=rule, mode=settings.llm_mode,
                ai_path=ai_path, force=False),
            timeout=240)
    except asyncio.TimeoutError:
        bus.log("warning", f"[{rt.vup}] AI 自动解读超时（>4 分钟），已跳过",
                rt.room_id)
        return
    except Exception as e:
        bus.log("warning",
                f"[{rt.vup}] AI 自动解读失败：{str(e)[:100]}", rt.room_id)
        return
    bus.log("info", f"[{rt.vup}] 🤖 AI 自动解读完成：{base}", rt.room_id)
    bus.emit("video", {"room_id": rt.room_id, "vup": rt.vup,
                       "status": "ai_done", "session": base})


def _schedule_auto_clip(rt: RoomRuntime, settings: Settings,
                        bus: EventBus, ended: dict) -> None:
    """正常下播后按开关起一个自动切片后台任务。

    只做轻量判断与建任务：切片涉及多次 ffmpeg 调用，不能卡住视频监督协程，
    否则主播快速重开播时新一场会迟迟不起录。
    """
    if not settings.clip_auto_clean and not settings.clip_auto_danmaku:
        return
    task = asyncio.create_task(_auto_clip_session(rt, settings, bus, ended))
    _bg_clips.add(task)
    task.add_done_callback(_bg_clips.discard)


def active_clip_count() -> int:
    """尚未完成的自动切片任务数；升级前用它判断下播后期是否收尾。"""
    return sum(1 for task in _bg_clips if not task.done())


async def drain_auto_clips(bus: EventBus | None = None,
                           timeout: float = AUTO_CLIP_DRAIN_TIMEOUT_SEC) -> bool:
    """等待已调度的切片任务结束；超时只告警，不阻断服务关闭。

    返回 True 表示全部结束，False 表示仍有任务未完成。调用前应先停掉房间监督，
    避免等待期间又有新任务加入。任务自身的异常已在切片流程内按窗口处理，
    这里只消费异常，防止关闭时出现未取回溯异常。
    """
    tasks = list(_bg_clips)
    pending = [t for t in tasks if not t.done()]
    if pending:
        _, still = await asyncio.wait(pending, timeout=max(0.0, timeout))
    else:
        still = set()
    for task in tasks:
        if task.done() and not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()
    if still:
        msg = f"仍有 {len(still)} 个自动切片任务未结束，服务将继续退出"
        if bus is not None:
            bus.log("warning", msg)
        return False
    return True


def _part_start_ts(meta: dict, part: str) -> float | None:
    """分段在绝对时间轴上的起点（场次开始计秒的换算基准）。"""
    for seg in meta.get("segments", []):
        if not seg.get("discarded") and str(seg.get("file")) == part:
            try:
                return float(seg.get("start_ts") or 0)
            except (TypeError, ValueError):
                return None
    return None


def _ensure_session_ass(meta: dict, meta_path: Path, out_dir: Path,
                        base: str, records_dir: Path, vup: str) -> Path | None:
    """返回本场 ASS 字幕路径；meta 未记录或文件缺失时按 jsonl 现场生成并回写。

    弹幕版切片必须依赖 ASS；生成器无可渲染事件时返回 None，调用方跳过弹幕版。
    """
    name = str(meta.get("ass") or "")
    if name:
        p = out_dir / name
        if p.is_file():
            return p
    jsonl = records_dir / vup / str(meta.get("jsonl") or "")
    try:
        name = generate_ass(jsonl, out_dir / f"{base}.ass", meta)
    except (OSError, RuntimeError):
        return None
    if not name:
        return None
    meta["ass"] = name
    try:
        write_meta(meta, meta_path)
    except OSError:
        pass
    return out_dir / name


def _unlink_quiet(path: Path | None) -> None:
    """删除半成品 / 临时文件，失败不影响主流程。"""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


async def _auto_clip_session(rt: RoomRuntime, settings: Settings,
                             bus: EventBus, ended: dict) -> None:
    """按本场规则高能窗口自动切片，分别产出无弹幕原片与弹幕烧录版。

    切片依据是 highlights.detect_highlights（与「高能时间轴」同口径），
    不依赖 AI 接口配置；每个窗口的失败只记 warning，不中断其它窗口。
    """
    # 延迟导入：高能检测只在下播后用到，保持录制主链路启动轻量
    from . import highlights as highlights_mod

    base = str(ended.get("base") or "")
    out_dir = settings.video_path() / rt.vup
    meta = load_meta(meta_path_for(out_dir, base))
    if not meta:
        bus.log("warning",
                f"[{rt.vup}] 自动切片跳过：场次元数据缺失（{base}）",
                rt.room_id)
        return
    jsonl = settings.records_dir / rt.vup / str(ended.get("jsonl") or "")
    if not jsonl.is_file():
        bus.log("warning",
                f"[{rt.vup}] 自动切片跳过：弹幕记录缺失（{base}）",
                rt.room_id)
        return
    ff = await asyncio.to_thread(media.find_ffmpeg)
    if not ff:
        bus.log("warning",
                f"[{rt.vup}] 自动切片跳过：未检测到 ffmpeg"
                f"（安装并加入 PATH 后下次下播生效）", rt.room_id)
        return

    clean_on = settings.clip_auto_clean
    danmaku_on = settings.clip_auto_danmaku
    bus.log("info",
            f"[{rt.vup}] ✂ 开始按高能窗口自动切片：{base}"
            f"（无弹幕 {'开' if clean_on else '关'} / "
            f"弹幕版 {'开' if danmaku_on else '关'}）",
            rt.room_id)
    try:
        rule = await asyncio.to_thread(
            highlights_mod.detect_highlights, jsonl, meta,
            AUTO_CLIP_WINDOW_SEC, AUTO_CLIP_TOP_N)
    except Exception as e:
        bus.log("warning",
                f"[{rt.vup}] 自动切片跳过：高能检测失败（{str(e)[:100]}）",
                rt.room_id)
        return
    windows = [w for w in (rule.get("windows") or []) if w.get("seek")]
    if not windows:
        bus.log("warning", f"[{rt.vup}] 自动切片跳过：本场没有可切的高能窗口",
                rt.room_id)
        return

    ass_path = None
    if danmaku_on:
        mpath = meta_path_for(out_dir, base)
        ass_path = _ensure_session_ass(meta, mpath, out_dir, base,
                                       settings.records_dir, rt.vup)
        if not ass_path:
            bus.log("warning",
                    f"[{rt.vup}] 弹幕版自动切片跳过：本场没有可用的弹幕字幕",
                    rt.room_id)

    clean_root = settings.clip_clean_root() / rt.vup
    danmaku_root = settings.clip_danmaku_root() / rt.vup
    t0 = float(meta.get("start_ts") or 0)
    done_clean = done_danmaku = 0

    for idx, win in enumerate(windows, 1):
        seek = win.get("seek") or {}
        part = str(seek.get("part") or "")
        start = float(seek.get("start_sec") or 0)
        end = float(seek.get("end_sec") or 0)
        if not part or end <= start:
            continue
        src = out_dir / part
        if not src.is_file():
            bus.log("warning",
                    f"[{rt.vup}] 自动切片跳过窗口 {idx}：分段文件不存在（{part}）",
                    rt.room_id)
            continue
        duration = min(end - start, AUTO_CLIP_MAX_SEC)
        try:
            stamp = datetime.fromtimestamp(
                float(win.get("start_ts") or 0)).strftime("%H%M%S")
        except (OSError, OverflowError, ValueError):
            stamp = f"{idx:02d}"

        if clean_on:
            dst = clean_root / f"{base}.clip_{idx:02d}_{stamp}.flv"
            try:
                await asyncio.to_thread(
                    media.cut_clip, src, dst, start, duration)
                done_clean += 1
            except Exception as e:
                _unlink_quiet(dst)
                bus.log("warning",
                        f"[{rt.vup}] 无弹幕切片失败（窗口 {idx}）："
                        f"{str(e)[:100]}", rt.room_id)

        if danmaku_on and ass_path:
            dst = danmaku_root / f"{base}.clip_{idx:02d}_{stamp}.danmaku.mp4"
            part_start = _part_start_ts(meta, part)
            offset = (max(0.0, part_start - t0) if part_start else 0.0) \
                + max(0.0, start)
            tmp_ass: Path | None = None
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                use_ass = ass_path
                if offset > 0:
                    tmp_ass = Path(tempfile.gettempdir()) / (
                        f"ldd_auto_clip_{base}_{idx}.ass")
                    await asyncio.to_thread(
                        media.shift_ass, ass_path, tmp_ass, offset)
                    use_ass = tmp_ass
                await asyncio.to_thread(
                    media.burn_subtitle, ff, src, use_ass, dst,
                    duration, None, start, duration)
                done_danmaku += 1
            except Exception as e:
                _unlink_quiet(dst)
                bus.log("warning",
                        f"[{rt.vup}] 弹幕版切片失败（窗口 {idx}）："
                        f"{str(e)[:100]}", rt.room_id)
            finally:
                _unlink_quiet(tmp_ass)

    if done_clean or done_danmaku:
        bus.log("info",
                f"[{rt.vup}] ✂ 自动切片完成：无弹幕 {done_clean} 个 / "
                f"弹幕版 {done_danmaku} 个（窗口共 {len(windows)} 个）",
                rt.room_id)
        bus.emit("video", {"room_id": rt.room_id, "vup": rt.vup,
                           "status": "auto_clip_done", "session": base,
                           "clean": done_clean, "danmaku": done_danmaku})
    else:
        bus.log("warning",
                f"[{rt.vup}] 自动切片未产出文件（{len(windows)} 个窗口全部失败）",
                rt.room_id)


def _jsonl_for_session(rt: RoomRuntime, start_ts: float) -> str:
    """本场弹幕记录文件名：优先当前录制文件，未落盘时按开播时刻推算。"""
    return rt.current_file or (
        f"live_{datetime.fromtimestamp(start_ts):%Y%m%d_%H%M}.jsonl")


def _unique_session_base(out_dir: Path, base: str) -> str:
    """同一分钟内重复开播时追加 -2、-3，避免覆盖上一场的 FLV / meta / 字幕。"""
    name = base
    n = 2
    while (meta_path_for(out_dir, name).exists()
           or (out_dir / f"{name}.flv").exists()):
        name = f"{base}-{n}"
        n += 1
    return name


async def _run_one_session(rt: RoomRuntime, session: LiveRoomSession,
                           settings: Settings, bus: EventBus) -> dict | None:
    """录一场。正常结束返回 {reason,base,jsonl}；提前放弃（取流失败/目录不可写）返回 None。"""
    out_dir = settings.video_path() / rt.vup
    want_qn = _eff_video_qn(rt, settings)
    try:
        play = await asyncio.to_thread(session.get_play_info, want_qn)
    except Exception as e:
        rt.video_error = str(e)[:120]
        bus.log("warning",
                f"[{rt.vup}] 获取视频流地址失败：{str(e)[:80]}，"
                f"{PLAY_RETRY_SEC}s 后重试", rt.room_id)
        bus.emit("room_state", rt.snapshot())
        await asyncio.sleep(PLAY_RETRY_SEC)
        return

    urls = list(play["urls"])
    start_ts = time.time()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        rt.video_error = f"视频目录创建失败: {e}"
        bus.log("error", f"[{rt.vup}] 视频目录不可写：{e}", rt.room_id)
        await asyncio.sleep(PLAY_RETRY_SEC)
        return
    base = _unique_session_base(
        out_dir, f"live_{datetime.now():%Y%m%d_%H%M}")
    # 弹幕记录按场落盘；跟随当前场次文件，ASS 字幕与高能时间轴才对得上
    jsonl_name = _jsonl_for_session(rt, start_ts)
    meta: dict = {
        "_type": "video_session",
        "version": 1,
        "room_id": session.real_room_id,
        "vup": rt.vup,
        "anchor_name": session.anchor_name,
        "title": session.title,
        "base": base,
        "start_ts": start_ts,
        "start_clock": datetime.fromtimestamp(start_ts)
            .strftime("%Y-%m-%d %H:%M:%S"),
        "end_ts": None,
        "qn": play["current_qn"],
        "qn_label": VIDEO_QN_LABELS.get(play["current_qn"],
                                        str(play["current_qn"])),
        "requested_qn": want_qn,
        "protocol": play["protocol"],
        "format": play["format"],
        "codec": play["codec"],
        "jsonl": jsonl_name,
        "segments": [],
        "ass": None,
    }
    mpath = meta_path_for(out_dir, base)
    write_meta(meta, mpath)

    rt.video_active = True
    rt.video_session = base
    rt.video_started_at = start_ts
    rt.video_qn = play["current_qn"]
    rt.video_error = ""
    downgrade = ""
    if play["current_qn"] < want_qn:
        downgrade = (f"（请求 {VIDEO_QN_LABELS.get(want_qn, want_qn)}"
                     f"被降档为 {meta['qn_label']}，登录有效 SESSDATA 可拿原画）")
    bus.log("info",
            f"[{rt.vup}] ▶ 视频开播直录：{base}.{play['format']} "
            f"[{meta['qn_label']}/{play['codec'].upper()}/{len(urls)} 个CDN]{downgrade}",
            rt.room_id)
    bus.emit("video", {"room_id": rt.room_id, "vup": rt.vup,
                       "status": "session_start", "session": base,
                       "qn": play["current_qn"]})
    bus.emit("room_state", rt.snapshot())

    headers = dict(P.HEADERS)
    cookie = session.ws_cookie_header()
    if cookie:
        headers["Cookie"] = cookie
    headers["Referer"] = f"https://live.bilibili.com/{rt.room_id}"

    end_reason = "live_end"
    node_idx = 0
    fast_fails = 0
    try:
        while True:
            free = _free_gb(out_dir)
            if free < settings.video_min_free_gb:
                end_reason = "disk"
                rt.video_error = (f"磁盘剩余 {free:.1f}GB 低于阈值 "
                                  f"{settings.video_min_free_gb}GB，已自动停录")
                bus.log("error",
                        f"[{rt.vup}] ⚠ 磁盘剩余仅 {free:.1f}GB，"
                        f"视频自动停录并告警；{DISK_RETRY_SEC // 60} 分钟后复检",
                        rt.room_id)
                bus.emit("video", {"room_id": rt.room_id, "vup": rt.vup,
                                   "status": "disk_low", "session": base,
                                   "free_gb": round(free, 1)})
                break

            kept = len(meta["segments"])
            seg_name = f"{base}.flv" if kept == 0 else f"{base}.p{kept + 1:02d}.flv"
            seg_path = out_dir / seg_name
            url = urls[node_idx % len(urls)]
            node_idx += 1
            rt.video_file = seg_name
            bus.emit("room_state", rt.snapshot())

            seg_start = time.time()
            outcome, detail = await _record_segment(
                rt, url, headers, seg_path, settings, out_dir)
            seg_end = time.time()
            seg_bytes = 0
            try:
                seg_bytes = seg_path.stat().st_size
            except OSError:
                pass

            if outcome == "ok":
                fast_fails = 0
            else:
                fast_fails += 1

            # 碎段丢弃（仅针对异常快断；正常下播/EVF 再短也保留）
            discarded = (outcome != "ok"
                         and seg_end - seg_start < MIN_SEG_SEC)
            if discarded:
                try:
                    seg_path.unlink(missing_ok=True)
                except OSError:
                    pass
                rt.video_bytes = max(0, rt.video_bytes - seg_bytes)

            seg_rec = {
                "file": seg_name,
                "start_ts": seg_start,
                "end_ts": seg_end,
                "bytes": seg_bytes,
                "node": url.split("/")[2] if "//" in url else "",
                "result": outcome,
                "detail": detail,
                "discarded": discarded,
            }
            meta["segments"].append(seg_rec)
            if not discarded:
                rt.video_segments = len([s for s in meta["segments"]
                                         if not s.get("discarded")])
            write_meta(meta, mpath)

            if outcome != "ok":
                bus.log("warning",
                        f"[{rt.vup}] 视频流中断（{detail}，"
                        f"{seg_end - seg_start:.0f}s/{seg_bytes // 1024}KB）"
                        + ("，碎段已丢弃，" if discarded else "，分段已保留，")
                        + "准备重连",
                        rt.room_id)

            # 判断是否真的下播（外部 API 是不可信源，这里只做一次确认）
            try:
                await asyncio.to_thread(session.refresh_info)
            except Exception:
                pass
            if session.live_status != 1:
                end_reason = "live_end"
                break

            # 仍在播 → 重连。全部 CDN 节点都快败过：退避并重新拉 play info
            if fast_fails > 0 and fast_fails % len(urls) == 0:
                cool = min(RECONNECT_BASE * 2 ** min(fast_fails - 1, 4),
                           RECONNECT_CAP) + random.randint(0, 3)
                bus.log("warning",
                        f"[{rt.vup}] 视频全部 {len(urls)} 个 CDN 节点快败，"
                        f"{cool}s 后重新获取流地址", rt.room_id)
                await asyncio.sleep(cool)
                try:
                    play = await asyncio.to_thread(
                        session.get_play_info, _eff_video_qn(rt, settings))
                    urls = list(play["urls"])
                    node_idx = 0
                    rt.video_qn = play["current_qn"]
                except Exception as e:
                    bus.log("warning",
                            f"[{rt.vup}] 重新获取视频流地址失败：{str(e)[:80]}，"
                            f"沿用旧地址重试", rt.room_id)
            else:
                wait = RECONNECT_BASE if outcome == "ok" else min(
                    RECONNECT_BASE * 2 ** min(fast_fails - 1, 4),
                    RECONNECT_CAP)
                await asyncio.sleep(wait + random.random())
                # 常规重连也刷新一次节点地址（URL 含时效参数）
                try:
                    play = await asyncio.to_thread(
                        session.get_play_info, _eff_video_qn(rt, settings))
                    urls = list(play["urls"])
                    node_idx = 0
                except Exception:
                    pass
    except asyncio.CancelledError:
        end_reason = "user_stop"
        raise
    finally:
        # 同步收尾：任务被取消时 await 会再次抛 CancelledError，故全部用同步 IO
        meta["end_ts"] = time.time()
        meta["end_reason"] = end_reason
        ass_path = out_dir / f"{base}.ass"
        try:
            ass_name = generate_ass(
                settings.records_dir / rt.vup / jsonl_name,
                ass_path, meta)
            meta["ass"] = ass_name
        except Exception as e:
            bus.log("warning",
                    f"[{rt.vup}] ASS 字幕生成失败：{str(e)[:80]}", rt.room_id)
        write_meta(meta, mpath)
        kept_segs = [s for s in meta["segments"] if not s.get("discarded")]
        total_bytes = sum(s["bytes"] for s in kept_segs)
        duration = int((meta["end_ts"] or start_ts) - start_ts)
        bus.log("info",
                f"[{rt.vup}] ■ 视频场次结束（{end_reason}）：{base} · "
                f"{len(kept_segs)} 段 / {total_bytes / 1024 / 1024:.1f}MB / "
                f"约 {duration // 60} 分钟，字幕 "
                f"{'已生成' if meta.get('ass') else '未生成'}",
                rt.room_id)
        bus.emit("video", {"room_id": rt.room_id, "vup": rt.vup,
                           "status": "session_end", "session": base,
                           "reason": end_reason,
                           "segments": len(kept_segs),
                           "bytes": total_bytes})
        rt.video_reset()
        bus.emit("room_state", rt.snapshot())
        if end_reason == "disk":
            # 冷却后再让监督协程重新门控，避免立即重新建流
            await asyncio.sleep(DISK_RETRY_SEC)

    return {"reason": end_reason, "base": base, "jsonl": jsonl_name}


async def _record_segment(rt: RoomRuntime, url: str, headers: dict,
                          seg_path: Path, settings: Settings,
                          out_dir: Path) -> tuple[str, str]:
    """拉一路 FLV 写一个分段。

    返回 (outcome, detail)：outcome=ok 表示服务端正常关闭连接（需重新判断下播/重连），
    其余为 http_error / bad_magic / timeout / network_error / disk_low。
    """
    timeout = httpx.Timeout(CONNECT_TIMEOUT, read=READ_TIMEOUT,
                            write=15, pool=15)
    bytes_since_check = 0
    last_flush = time.time()
    try:
        async with httpx.AsyncClient(timeout=timeout,
                                     follow_redirects=True) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code != 200:
                    return ("http_error", f"HTTP {resp.status_code}")
                ctype = resp.headers.get("content-type", "")
                aiter = resp.aiter_bytes(CHUNK_BYTES)
                try:
                    first = await aiter.__anext__()
                except StopAsyncIteration:
                    return ("network_error", "响应无数据")
                except httpx.HTTPError as e:
                    return ("network_error", type(e).__name__)
                if not first.startswith(FLV_MAGIC):
                    return ("bad_magic",
                            f"非FLV数据 {first[:8]!r} ({ctype})")
                with seg_path.open("wb") as f:
                    f.write(first)
                    rt.video_bytes += len(first)
                    bytes_since_check += len(first)
                    async for chunk in aiter:
                        f.write(chunk)
                        rt.video_bytes += len(chunk)
                        bytes_since_check += len(chunk)
                        now = time.time()
                        if now - last_flush >= 2:
                            f.flush()
                            last_flush = now
                        if bytes_since_check >= DISK_CHECK_BYTES:
                            bytes_since_check = 0
                            if _free_gb(out_dir) < settings.video_min_free_gb:
                                raise DiskLowError("disk low")
                return ("ok", "eof")
    except DiskLowError:
        return ("disk_low", "磁盘空间不足")
    except httpx.ReadTimeout:
        return ("timeout", f"{READ_TIMEOUT}s 无数据")
    except httpx.HTTPError as e:
        return ("network_error", f"{type(e).__name__}: {str(e)[:60]}")
    except OSError as e:
        return ("io_error", f"{type(e).__name__}: {str(e)[:60]}")


# ASS 旁挂弹幕字幕（v2：原生观感渲染）

def _ass_time(sec: float) -> str:
    """秒 → ASS 时间戳 H:MM:SS.cc（负值按 0 处理）。"""
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _ass_escape(text: str) -> str:
    """转义弹幕文本：花括号换成全角（防被当成 ASS 覆写标签），换行折成空格。"""
    return (text.replace("{", "｛").replace("}", "｝")
                .replace("\r", " ").replace("\n", " ")
                .strip())


def _text_px(text: str, font_h: float) -> float:
    """估算文本像素宽：中文/全角 ≈ 1.02em，ASCII ≈ 0.55em（用于车道碰撞与折行）。"""
    return sum(font_h * 1.02 if ord(c) > 0x2E7F else font_h * 0.55
               for c in text)


def _ass_color(rgb: int, alpha: int = 0) -> str:
    """0xRRGGBB 整数 + alpha(0 不透 / 255 全透) → ASS &HAABBGGRR。"""
    r = (rgb >> 16) & 0xFF
    g = (rgb >> 8) & 0xFF
    b = rgb & 0xFF
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


def _ass_hex(hex_color: str, alpha: int = 0) -> str:
    """#RRGGBB → ASS 颜色。"""
    return _ass_color(int(str(hex_color).lstrip("#"), 16), alpha)


def _danmaku_color_tags(rgb: int, alpha: int) -> str:
    """普通弹幕的 PrimaryColour 与透明度标签。

    行内 \\1c 只写六位 BGR，alpha 单独交给 \\1a。把非零 alpha 拼进八位 \\1c
    会让部分 libass 解析失败并沿用样式白色，50% 透明度下彩色弹幕因此全部变白。
    """
    bgr = _ass_color(rgb)[4:]       # 去掉 &H 与两位 alpha，只留 BBGGRR
    return f"\\1c&H{bgr}&\\1a&H{alpha:02X}&"


def _fit_single_line(text: str, font_h: float, max_w: float) -> str:
    """把标题压进可用宽度；超长时逐字砍掉尾部并补省略号。"""
    if _text_px(text, font_h) <= max_w:
        return text
    while text and _text_px(text + "…", font_h) > max_w:
        text = text[:-1]
    return text + "…" if text else "…"


def _wrap_text(text: str, font_h: float, max_w: float,
               max_lines: int = 0) -> list[str]:
    """按估算字宽逐字折行（CJK 可任意断点）；max_lines=0 时不限制行数。"""
    lines: list[str] = []
    cur = ""
    cur_w = 0.0
    for ch in text:
        if ch == "\t":
            ch = " "
        cw = font_h * (1.0 if ord(ch) > 0x2E7F else 0.55)
        if cur and cur_w + cw > max_w:
            lines.append(cur)
            if max_lines and len(lines) >= max_lines:
                return lines
            cur, cur_w = "", 0.0
        cur += ch
        cur_w += cw
    if cur and (not max_lines or len(lines) < max_lines):
        lines.append(cur)
    return lines


class _ScrollLane:
    """一条弹幕车道：最后一条滚动弹幕 + 顶/底固定弹幕占用区间表。"""

    __slots__ = ("last_t", "last_w", "fixed")

    def __init__(self) -> None:
        self.last_t: float | None = None
        self.last_w: float = 0.0
        self.fixed: list[tuple[float, float]] = []

    def scroll_ok(self, t: float, w: float, dur: float,
                  v: float, W: float, gap: float) -> bool:
        """t 时刻发射这条滚动弹幕，是否会与固定弹幕或车道内上一条重叠。"""
        end = t + dur
        for fs, fe in self.fixed:
            if t < fe and fs < end:
                return False  # 可见区间与固定弹幕占用窗相交
        if self.last_t is None:
            return True
        # 同速弹幕间距恒定：新条锚点在 W，前条右边缘在 W-v·dt+last_w，
        # 不重叠要求 v·dt ≥ 前条宽 + gap（前条已完全出屏更无约束）
        dt = v * (t - self.last_t)
        return dt >= W or dt >= self.last_w + gap

    def scroll_emit_time(self, t: float, w: float, dur: float,
                         v: float, W: float, gap: float) -> float:
        """该车道最早可发射时刻（含固定窗避让），可能 > t。"""
        te = t
        if self.last_t is not None:
            need = (self.last_w + gap) / v
            if te < self.last_t + need and v * (te - self.last_t) < W:
                te = self.last_t + need
        # 固定窗避让：发射后整个可见区间不得与任何固定窗相交
        for _ in range(8):
            hit = None
            end = te + dur
            for fs, fe in self.fixed:
                if te < fe and fs < end:
                    hit = fe
                    break
            if hit is None:
                break
            te = max(te, hit)
        return te

    def add_fixed(self, t: float, dur: float) -> None:
        """登记一条固定弹幕的占用窗，顺手清掉已过期的窗。"""
        self.fixed.append((t, t + dur))
        # 只保留未过期的占用窗
        self.fixed = [(s, e) for s, e in self.fixed if e > t]

    def put_scroll(self, t: float, w: float) -> None:
        """记下本车道刚发射的滚动弹幕，供下一条做碰撞判断。"""
        self.last_t, self.last_w = t, w


def _resolve_dims(ass_path: Path, meta: dict, style, ffmpeg_info) -> tuple[int, int, str]:
    """确定字幕画布尺寸，优先级：样式手动画布 > meta 缓存 > FLV 头部解析 >
    ffmpeg 探测 > 默认 1920×1080。探测成功的结果写入 meta['dims'] 缓存（不落盘，
    由调用方随 ass 字段一起 write_meta）。"""
    if style.canvas_mode == "manual":
        return style.canvas_w, style.canvas_h, "manual"
    cached = meta.get("dims")
    if isinstance(cached, dict):
        try:
            w, h = int(cached["w"]), int(cached["h"])
            if 160 <= w <= 7680 and 160 <= h <= 4320:
                return w, h, str(cached.get("source") or "cache")
        except (KeyError, TypeError, ValueError):
            pass
    base = ass_path.stem
    out_dir = ass_path.parent
    candidates: list[Path] = []
    for s in meta.get("segments", []):
        fn = str(s.get("file") or "")
        if fn and not s.get("discarded"):
            candidates.append(out_dir / fn)
    if not candidates:
        # meta 未收尾 / 进行中场次：按场次前缀认回第一个分段
        candidates = sorted(p for p in out_dir.glob(f"{base}*.flv")
                            if ".clip_" not in p.name)
    for p in candidates:
        try:
            if p.is_file():
                dims = flv_meta.probe_flv_file(p)
                if dims:
                    meta["dims"] = {"w": dims[0], "h": dims[1], "source": "flv"}
                    return dims[0], dims[1], "flv"
        except OSError:
            continue
    if ffmpeg_info:
        for p in candidates:
            try:
                if p.is_file():
                    dims = media.probe_dims(ffmpeg_info, p)
                    if dims:
                        meta["dims"] = {"w": dims[0], "h": dims[1],
                                        "source": "ffmpeg"}
                        return dims[0], dims[1], "ffmpeg"
            except OSError:
                continue
    return 1920, 1080, "default"


def _read_events(jsonl_path: Path, t0: float, t1: float) -> list[dict]:
    """扫描同日 jsonl，抽取本场时间窗内的弹幕/SC 事件（按 ts 稳定排序）。"""
    rows: list[dict] = []
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                ts = float(rec.get("ts") or 0)
                if not ts or ts < t0 - 1 or ts > t1 + 1:
                    continue
                typ = rec.get("_type")
                if typ == "danmaku" and rec.get("text"):
                    try:
                        color = int(rec.get("color") or 0)
                    except (TypeError, ValueError):
                        color = 0
                    try:
                        mode = int(rec.get("mode") or 1)
                    except (TypeError, ValueError):
                        mode = 1
                    rows.append({"ts": ts, "kind": "danmaku",
                                 "text": rec["text"], "color": color,
                                 "mode": mode})
                elif typ == "super_chat" and rec.get("text"):
                    rows.append({
                        "ts": ts, "kind": "super_chat",
                        "text": rec["text"],
                        "uname": str(rec.get("uname_anon") or ""),
                        "price": float(rec.get("price_rmb") or 0),
                        "sc_time": int(rec.get("sc_time") or 0),
                        "sc_bg": str(rec.get("sc_bg") or ""),
                        "sc_fg": str(rec.get("sc_fg") or ""),
                        "sc_price_color": str(rec.get("sc_price_color") or ""),
                    })
    except OSError:
        return []
    rows.sort(key=lambda r: r["ts"])
    return rows


def generate_ass(jsonl_path: Path, ass_path: Path, meta: dict,
                 style=None, ffmpeg_info=None) -> str | None:
    """从同日 jsonl 抽取本场时间窗内的弹幕/SC，生成原生观感旁挂 ASS 字幕。

    返回生成的文件名；无任何事件时返回 None（不写空文件）。
    style 缺省读取全局弹幕样式（config/danmaku_style.json，改完即生效）；
    ffmpeg_info 缺省时内部检测（仅在 FLV 头部解析不到尺寸时兜底用）。
    """
    from .danmaku_style import get_store, sc_tier_colors

    if style is None:
        style = get_store().style
    if ffmpeg_info is None:
        ffmpeg_info = media.find_ffmpeg()
    t0 = float(meta.get("start_ts") or 0)
    t1 = float(meta.get("end_ts") or time.time())
    if not t0 or not jsonl_path.exists():
        return None
    rows = _read_events(jsonl_path, t0, t1)
    if not rows:
        return None

    W, H, dims_src = _resolve_dims(ass_path, meta, style, ffmpeg_info)
    # 布局常量（随真实分辨率自适应）
    S = max(16, round(H / 28 * float(style.font_scale)))
    LH = round(S * 1.25)
    margin = max(6, round(H * 0.02))
    lanes_n = max(1, int((H * float(style.area_ratio) - margin) // LH))
    T = style.cross_seconds()
    v = W / T                      # 像素/秒，所有滚动弹幕等速
    gap = S * 0.25
    alpha = round(255 * (1.0 - float(style.opacity)))
    outline = int(style.outline)
    bold = -1 if style.bold else 0
    ML = MR = max(8, round(W * 0.01))
    FIXED_DUR = 5.0
    MAX_DELAY = 2.0

    header = f"""[Script Info]
Title: {meta.get('base', 'live')} {_ass_escape(meta.get('title', ''))}
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes
Collisions: Normal

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Danmaku,{style.font_family},{S},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,{bold},0,0,0,100,100,0,0,1,{outline},0,7,{ML},{MR},0,1
Style: FixedTop,{style.font_family},{S},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,{bold},0,0,0,100,100,0,0,1,{outline},0,8,{ML},{MR},{margin},1
Style: FixedBottom,{style.font_family},{S},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,{bold},0,0,0,100,100,0,0,1,{outline},0,2,{ML},{MR},{margin},1
Style: SCPlain,{style.font_family},{round(S * 1.05)},&H0030D7FF,&H0030D7FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,{max(1, outline)},0,2,{ML},{MR},{round(H * 0.06)},1
Style: SCDraw,{style.font_family},{S},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lanes = [_ScrollLane() for _ in range(lanes_n)]
    events: list[tuple[float, str]] = []   # (start_sec, Dialogue 行)

    # SC 卡片栈：活动卡片（底边随新卡上推，旧卡用切段实现位置跳变）
    sc_scale = max(0.6, min(float(style.sc_font_scale), 2.0))
    sc_op = max(0.1, min(float(style.sc_opacity) / 100.0, 1.0))
    sc_alpha = round(255 * (1.0 - sc_op))
    sc_bg_alpha = 255 - round(255 * sc_op * 0.85)
    CW = max(1, round(W * float(style.sc_width) / 100.0))
    cw_xl = min(max(0, round(W * float(style.sc_x) / 100.0)), W - CW)
    cw_xr = cw_xl + CW
    base_sc_bottom = H - round(H * float(style.sc_bottom) / 100.0)
    min_sc_ch = round(H * float(style.sc_min_height) / 100.0)
    bar_w = max(2, round(S * 0.09 * sc_scale))
    pad = max(2, round(S * 0.5 * sc_scale))
    gap_v = max(4, round(S * 0.35))
    tx = cw_xl + pad + bar_w + round(S * 0.35 * sc_scale)
    text_w = max(8.0, CW - (tx - cw_xl) - pad)
    hs = max(8, round(S * 0.72 * sc_scale))   # 标题行字号
    bs = max(9, round(S * 0.92 * sc_scale))   # 正文字号
    header_h = round(hs * 1.4)
    body_lh = round(bs * 1.3)
    active_sc: list[dict] = []    # {t,end,bottom,segs:[(start,end,bottom)]}
    done_sc: list[dict] = []      # 已自然到期的卡：时间轴 Dialogue 仍须渲染

    def _hex6(v) -> bool:
        return isinstance(v, str) and bool(re.fullmatch(r"#[0-9a-fA-F]{6}", v))

    def emit_sc_card(ev: dict, t: float) -> None:
        nonlocal active_sc
        expired = [c for c in active_sc if c["end"] <= t]
        if expired:
            done_sc.extend(expired)
        active_sc = [c for c in active_sc if c["end"] > t]
        bg_hex = ev["sc_bg"]
        accent = ev["sc_price_color"]
        if not _hex6(bg_hex):
            bg_hex, accent0 = sc_tier_colors(ev["price"])
            accent = accent if _hex6(accent) else accent0
        elif not _hex6(accent):
            accent = sc_tier_colors(ev["price"])[1]
        fg = ev["sc_fg"] if _hex6(ev["sc_fg"]) else "#FFFFFF"
        dur = max(5, min(ev["sc_time"] or 10, 300))
        uname = _ass_escape(ev["uname"])[:24] or "观众"
        title = _fit_single_line(f"{uname} · ¥{ev['price']:g}", hs, text_w)
        body_lines = _wrap_text(_ass_escape(ev["text"])[:120], bs, text_w)
        natural_ch = 2 * pad + header_h + max(1, len(body_lines)) * body_lh
        ch = max(natural_ch, min_sc_ch)
        # 普通卡片完全使用用户底边距；长卡最高只能顶到 y=0，再长则底部出画
        card_bottom = max(base_sc_bottom, ch)
        # 旧卡全部上移（在 t 时刻切段：前段止于 t，新段从 t 起到各自 end）
        # 最新一张旧卡贴在新卡顶边之上，再依次按各自卡高向上排
        new_bottom = card_bottom - ch - gap_v
        for c in reversed(active_sc):
            top_seg = c["segs"][-1]
            top_seg["end"] = t
            old_ch = int(c["geom"]["ch"])
            c["segs"].append({"start": t, "end": c["end"],
                              "bottom": new_bottom})
            new_bottom -= old_ch + gap_v
        card = {"t": t, "end": t + dur, "bottom": card_bottom,
                "segs": [{"start": t, "end": t + dur,
                          "bottom": card_bottom}]}
        active_sc.append(card)
        # 几何在所有卡片位置确定后统一落行（渲染放到扫描结束后）
        card["geom"] = {
            "bg": bg_hex, "accent": accent, "fg": fg,
            "title": title, "price": ev["price"],
            "lines": body_lines, "ch": ch,
        }

    def flush_sc_cards(cards: list[dict]) -> None:
        for c in cards:
            g = c["geom"]
            for seg in c["segs"]:
                if seg["end"] <= seg["start"]:
                    continue
                yb = seg["bottom"]
                yt = yb - g["ch"]
                st, en = _ass_time(seg["start"]), _ass_time(seg["end"])
                events.append((seg["start"],
                    f"Dialogue: 2,{st},{en},SCDraw,,0,0,0,,"
                    f"{{\\p1\\an7\\pos(0,0)\\bord0\\shad0\\1c"
                    f"{_ass_hex(g['bg'])}&\\1a&H{sc_bg_alpha:02X}&}}"
                    f"m {cw_xl} {yt} l {cw_xr} {yt} l {cw_xr} {yb} "
                    f"l {cw_xl} {yb}{{\\p0}}"))
                events.append((seg["start"],
                    f"Dialogue: 2,{st},{en},SCDraw,,0,0,0,,"
                    f"{{\\p1\\an7\\pos(0,0)\\bord0\\shad0\\1c"
                    f"{_ass_hex(g['accent'])}&\\1a&H{sc_alpha:02X}&}}"
                    f"m {cw_xl} {yt} l {cw_xl + bar_w} {yt} "
                    f"l {cw_xl + bar_w} {yb} l {cw_xl} {yb}{{\\p0}}"))
                ty = yt + pad // 2
                events.append((seg["start"],
                    f"Dialogue: 3,{st},{en},SCDraw,,0,0,0,,"
                    f"{{\\an7\\pos({tx},{ty})\\bord1\\shad0\\fs{hs}"
                    f"\\1c{_ass_hex(g['accent'])}&\\1a&H{sc_alpha:02X}&"
                    f"\\3a&H{sc_alpha:02X}&}}"
                    f"{g['title']}"))
                bx = ty + header_h
                body = "\\N".join(g["lines"])
                events.append((seg["start"],
                    f"Dialogue: 3,{st},{en},SCDraw,,0,0,0,,"
                    f"{{\\an7\\pos({tx},{bx})\\bord1\\shad0\\fs{bs}"
                    f"\\1c{_ass_hex(g['fg'])}&\\1a&H{sc_alpha:02X}&"
                    f"\\3a&H{sc_alpha:02X}&}}{body}"))

    for ev in rows:
        rel = ev["ts"] - t0
        if ev["kind"] == "super_chat":
            if style.sc_card:
                emit_sc_card(ev, rel)
            else:
                # 卡片关闭：SC 作为底部固定金色字幕，占用底部车道 10s
                text = _ass_escape(
                    f"【SC ¥{ev['price']:g} {ev['uname']}】{ev['text']}")[:120]
                w = _text_px(text, S * 1.05)
                for lane in range(lanes_n - 1, -1, -1):
                    if all(not (rel < fe and fs < rel + 10.0)
                           for fs, fe in lanes[lane].fixed):
                        y = H - margin - (lanes_n - 1 - lane) * LH
                        lanes[lane].add_fixed(rel, 10.0)
                        color = _ass_color(0xFFD730, 0)
                        events.append((rel,
                            f"Dialogue: 1,{_ass_time(rel)},"
                            f"{_ass_time(rel + 10.0)},SCPlain,,0,0,0,,"
                            f"{{\\an2\\pos({W // 2},{y})\\1c{color}}}{text}"))
                        break
            continue

        # 普通弹幕
        text = _ass_escape(ev["text"])[:120]
        if not text:
            continue
        w = _text_px(text, S)
        dur = (W + w) / v
        mode = ev["mode"] if style.fixed_mode else 1
        if mode == 5:  # 顶部固定
            placed = False
            for lane in range(lanes_n):
                if all(not (rel < fe and fs < rel + FIXED_DUR)
                       for fs, fe in lanes[lane].fixed):
                    y = margin + lane * LH
                    lanes[lane].add_fixed(rel, FIXED_DUR)
                    rgb = ev["color"] if (style.show_color and ev["color"]) else 0xFFFFFF
                    events.append((rel,
                        f"Dialogue: 1,{_ass_time(rel)},{_ass_time(rel + FIXED_DUR)},"
                        f"FixedTop,,0,0,0,,{{\\an8\\pos({W // 2},{y})"
                        f"{_danmaku_color_tags(rgb, alpha)}}}{text}"))
                    placed = True
                    break
            continue
        if mode == 4:  # 底部固定
            placed = False
            for lane in range(lanes_n - 1, -1, -1):
                if all(not (rel < fe and fs < rel + FIXED_DUR)
                       for fs, fe in lanes[lane].fixed):
                    y = H - margin - (lanes_n - 1 - lane) * LH
                    lanes[lane].add_fixed(rel, FIXED_DUR)
                    rgb = ev["color"] if (style.show_color and ev["color"]) else 0xFFFFFF
                    events.append((rel,
                        f"Dialogue: 1,{_ass_time(rel)},{_ass_time(rel + FIXED_DUR)},"
                        f"FixedBottom,,0,0,0,,{{\\an2\\pos({W // 2},{y})"
                        f"{_danmaku_color_tags(rgb, alpha)}}}{text}"))
                    placed = True
                    break
            continue
        # 滚动（mode 1/2/3 及其它）
        lane_idx = -1
        for i, lane in enumerate(lanes):
            if lane.scroll_ok(rel, w, dur, v, W, gap):
                lane_idx = i
                break
        emit_t = rel
        if lane_idx < 0:
            # 全车道暂不可用：选最早可发射车道，延后 ≤2s，再超则丢弃
            best_i, best_t = 0, float("inf")
            for i, lane in enumerate(lanes):
                te = lane.scroll_emit_time(rel, w, dur, v, W, gap)
                if te < best_t:
                    best_t, best_i = te, i
            if best_t - rel > MAX_DELAY:
                continue
            lane_idx, emit_t = best_i, best_t
        y = margin + lane_idx * LH + max(0, (LH - S) // 2)
        lanes[lane_idx].put_scroll(emit_t, w)
        rgb = ev["color"] if (style.show_color and ev["color"]) else 0xFFFFFF
        events.append((emit_t,
            f"Dialogue: 0,{_ass_time(emit_t)},{_ass_time(emit_t + dur)},"
            f"Danmaku,,0,0,0,,{{\\an7\\move({W},{y},{-round(w)},{y})"
            f"{_danmaku_color_tags(rgb, alpha)}}}{text}"))

    # 已自然到期与仍存活的卡片都要渲染（到期仅表示时间轴停留结束）
    flush_sc_cards(done_sc + active_sc)

    events.sort(key=lambda x: (x[0], 0))
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path.write_text(
        header + "\n".join(line for _, line in events) + "\n",
        encoding="utf-8")
    return ass_path.name
