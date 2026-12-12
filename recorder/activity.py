"""升级前的活动任务登记。

这里只保存任务类别与计数，不保存请求参数、弹幕内容或文件路径。HTTP 请求和
后台任务共用同一份登记表；状态查询本身不登记，避免轮询接口把升级永久挡住。
"""
from __future__ import annotations

import contextlib
import threading
from collections import defaultdict

# 对外只展示这些固定文案，异常和内部任务名不直接进入更新面板。
REASONS = {
    "record": "直播或弹幕记录尚未结束",
    "video": "视频直录尚未结束",
    "report": "战报或产物脚本尚未完成",
    "clip": "切片、字幕或视频转码尚未完成",
    "export": "导出或 MP4 生成尚未完成",
    "analysis": "AI 解读、去重或数据分析尚未完成",
    "request": "有耗时操作尚未完成",
    "unknown": "无法确认后台任务是否结束",
}

_lock = threading.RLock()
_counts: dict[str, int] = defaultdict(int)
_maintenance_owner = ""


@contextlib.contextmanager
def busy(kind: str = "request"):
    """登记一段正在执行的操作；同步函数和线程内也可使用。"""
    key = kind if kind in REASONS else "unknown"
    with _lock:
        _counts[key] += 1
    try:
        yield
    finally:
        with _lock:
            left = _counts.get(key, 0) - 1
            if left > 0:
                _counts[key] = left
            else:
                _counts.pop(key, None)


def try_begin(kind: str = "request") -> bool:
    """维护闭锁开启时拒绝新任务；否则原子登记一个活动请求。"""
    key = kind if kind in REASONS else "unknown"
    with _lock:
        if _maintenance_owner:
            return False
        _counts[key] += 1
        return True


def end(kind: str = "request") -> None:
    """释放 try_begin 或 busy 登记的计数。"""
    key = kind if kind in REASONS else "unknown"
    with _lock:
        left = _counts.get(key, 0) - 1
        if left > 0:
            _counts[key] = left
        else:
            _counts.pop(key, None)


_SENSITIVE_EXACT = {
    "/api/start-all",
    "/api/analysis",
    "/api/dedup/run",
    "/api/dedup/run-batch",
    "/api/report/summary",
    "/api/report/image",
    "/api/report/animated",
    "/api/report/animated/tab",
    "/api/report/animated/mp4",
    "/api/videos/ecg-seek",
    "/api/videos/ai-analyze",
    "/api/videos/export-sub",
    "/api/videos/cut",
    "/api/videos/cut-sub",
    "/api/videos/regenerate-ass",
}
_SENSITIVE_PREFIXES = ("/api/rooms/",)


def sensitive_request(method: str, path: str) -> str:
    """返回需要被升级闭锁保护的请求类别；控制类请求返回空串。"""
    if method.upper() in ("GET", "HEAD", "OPTIONS"):
        return ""
    path = path.split("?", 1)[0].rstrip("/") or "/"
    if path in _SENSITIVE_EXACT:
        if path.startswith("/api/videos/"):
            return "clip"
        if path.startswith("/api/report/"):
            return "export"
        return "analysis"
    if path.startswith(_SENSITIVE_PREFIXES) and path.endswith("/start"):
        return "record"
    return ""


def active_reasons() -> list[str]:
    """返回当前登记的中文忙因；未知类别也按忙碌处理。"""
    with _lock:
        kinds = list(_counts)
    return [REASONS[k] for k in kinds if _counts.get(k, 0) > 0]


def snapshot() -> dict[str, int]:
    """返回各类任务计数副本，供测试和诊断使用。"""
    with _lock:
        return dict(_counts)


def reset() -> None:
    """清空登记与维护状态，仅用于测试隔离。"""
    global _maintenance_owner
    with _lock:
        _counts.clear()
        _maintenance_owner = ""


def enter_maintenance(owner: str = "update") -> bool:
    """进入升级维护闭锁；已有其他持有者时返回 False。"""
    global _maintenance_owner
    token = str(owner or "update")
    with _lock:
        if _maintenance_owner:
            return False
        _maintenance_owner = token
        return True


def leave_maintenance(owner: str | None = None) -> None:
    """释放指定持有者的闭锁；不传 owner 仅用于测试或服务整体关闭。"""
    global _maintenance_owner
    with _lock:
        if owner is None or owner == _maintenance_owner:
            _maintenance_owner = ""


def maintenance() -> bool:
    with _lock:
        return bool(_maintenance_owner)
