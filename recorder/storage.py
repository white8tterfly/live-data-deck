"""jsonl 落盘：弹幕记录（records/）与房管处置弱标签（weak_label/）。

懒落盘原则：仅 live_status==1（真实开播）才建文件；
未开播(0)/轮播(2) 不创建任何文件，内容直接丢弃。

弹幕记录一场一直播一个文件（live_YYYYMMDD_HHMM.jsonl）；同一场短暂掉线
恢复时续写原文件，标题或开播时间变了就另起文件，避免两场串在一个文件里。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .models import RoomRuntime
from .session import LiveRoomSession

# 同场续写窗口：误收下播事件、短暂断线恢复时，间隔小于该值仍算同一场
SESSION_MERGE_WINDOW_SEC = 30 * 60


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def _latest_session_file(out_dir: Path) -> Path | None:
    """找该主播目录下最后写入的弹幕记录，排除去重产物。"""
    latest, latest_mtime = None, -1.0
    for path in out_dir.glob("live_*.jsonl"):
        if path.name.endswith(".dedup.jsonl"):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime > latest_mtime:
            latest, latest_mtime = path, mtime
    return latest


def _read_header(path: Path) -> dict:
    """读首行场次头；文件缺失、首行损坏或不是 session_header 时返回空字典。"""
    try:
        with path.open("r", encoding="utf-8") as f:
            first = f.readline()
        obj = json.loads(first)
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(obj, dict) and obj.get("_type") == "session_header":
        return obj
    return {}


def _same_session(header: dict, session: LiveRoomSession) -> bool:
    """判断候选文件是否属于当前这场直播。

    标题非空且一致；双方都带 live_start 时还须一致——同一主播一天开两场
    常用相同标题，开播时间才是区分依据（缺该字段的老文件退回标题判定）。
    """
    title = str(header.get("title") or "").strip()
    if not title or title != (session.title or "").strip():
        return False
    prev_start = str(header.get("live_start") or "").strip()
    cur_start = (getattr(session, "live_start_str", "") or "").strip()
    if prev_start and cur_start:
        return prev_start == cur_start
    return True


def _new_session_name(out_dir: Path) -> str:
    """按当前时刻生成场次文件名；同一分钟已有非空文件时追加 -2、-3 避让。"""
    stem = f"live_{datetime.now():%Y%m%d_%H%M}"
    name = f"{stem}.jsonl"
    seq = 2
    while True:
        try:
            size = (out_dir / name).stat().st_size
        except OSError:
            return name
        if size == 0:
            return name
        name = f"{stem}-{seq}.jsonl"
        seq += 1


def ensure_out_file(session: LiveRoomSession, rt: RoomRuntime,
                    records_dir: Path) -> Path | None:
    """确认开播才创建/复用本场 jsonl 并写场次头（已有文件则直接复用）。

    续写候选须同时满足：最后写入在 SESSION_MERGE_WINDOW_SEC 内、
    标题与开播时间一致；任一条不满足就新建文件。
    """
    if rt.current_file:
        return records_dir / rt.vup / rt.current_file
    if session.live_status != 1:
        return None
    try:
        session.refresh_info()
    except Exception:
        pass
    if session.live_status != 1:
        return None
    out_dir = records_dir / rt.vup
    out_dir.mkdir(parents=True, exist_ok=True)

    name = ""
    latest = _latest_session_file(out_dir)
    if latest is not None:
        try:
            gap = time.time() - latest.stat().st_mtime
        except OSError:
            gap = SESSION_MERGE_WINDOW_SEC + 1
        if gap <= SESSION_MERGE_WINDOW_SEC and _same_session(
                _read_header(latest), session):
            name = latest.name
    if not name:
        name = _new_session_name(out_dir)

    out_file = out_dir / name
    if (not out_file.exists()) or out_file.stat().st_size == 0:
        header = {
            "_type": "session_header", "room_id": session.real_room_id,
            "vup": rt.vup, "anchor_name": session.anchor_name,
            "title": session.title, "live_status": session.live_status,
            "cover_url": getattr(session, "cover_url", ""),
            "live_start": getattr(session, "live_start_str", ""),
            "collected_at": datetime.now(timezone.utc).isoformat(),
        }
        with out_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(header, ensure_ascii=False) + "\n")
    rt.current_file = name
    return out_file


def append_record(out_file: Path, rec: dict, rt: RoomRuntime, kind: str) -> None:
    """追加一行 jsonl 并同步刷新运行时计数（kind 决定 counters 键）。"""
    rt.bump(kind)
    with out_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def append_moderation(out_dir: Path, vup: str, rec: dict) -> Path:
    """把房管处置弱标签追加到 weak_YYYYMMDD.jsonl，返回落盘路径。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"weak_{_today()}.jsonl"
    with out_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return out_file


def read_records_range(path: Path, start_ts: float, end_ts: float,
                       limit: int) -> dict:
    """按时间区间读取一场 jsonl 里的弹幕 / SC / 礼物，供高能窗口页内预览。

    文件按写入顺序追加，时间戳基本单调；命中上限后立即停止扫描，避免长场次
    为了统计数据把整个文件读完。返回 {messages, truncated}，消息字段已裁剪：
    ts / type / text / uname / price（SC 金额）/ color（弹幕原色）。
    文件不存在抛 FileNotFoundError，读取失败抛 OSError。
    """
    messages: list[dict] = []
    truncated = False
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("_type")
            if kind not in ("danmaku", "super_chat", "gift", "guard"):
                continue
            try:
                ts = int(rec.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if ts < start_ts or ts > end_ts:
                continue
            text = str(rec.get("text") or "").strip()
            if kind == "gift":
                text = f"赠送 {rec.get('gift_name') or '礼物'} ×{rec.get('num') or 1}"
            elif kind == "guard":
                text = f"开通 {rec.get('guard_name') or '大航海'} ×{rec.get('num') or 1}"
            if not text:
                continue
            item = {"ts": ts, "type": kind, "text": text[:120],
                    "uname": str(rec.get("uname_anon") or "")[:40]}
            if kind == "super_chat":
                try:
                    item["price"] = float(rec.get("price_rmb") or 0)
                except (TypeError, ValueError):
                    item["price"] = 0.0
            if kind == "danmaku":
                try:
                    color = int(rec.get("color") or 0)
                except (TypeError, ValueError):
                    color = 0
                if color > 0:
                    item["color"] = color
            messages.append(item)
            if len(messages) >= limit:
                truncated = True
                break
    return {"messages": messages, "truncated": truncated}
