"""房间运行时状态模型（录制协程写、管理器读、API 序列化）。"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

# 0=未开播 1=直播中 2=轮播
STATUS_TEXT = {0: "未开播", 1: "直播中", 2: "轮播"}


@dataclass
class RoomRuntime:
    """单房间运行态：录制协程写入、管理器读取、API 序列化给前端。

    统计类字段（counters / _rate_window / _ecg_buckets）只存内存，进程重启即清零。
    """
    room_id: int
    vup: str
    enabled: bool = True

    # 任务/连接状态
    running: bool = False          # 录制协程是否存活
    connected: bool = False        # WS 是否在线
    live_status: int = 0           # 最近一次开播状态
    anchor_name: str = ""          # 主播昵称（Room/get_info）
    title: str = ""                # 直播标题
    title_filtered: bool = False   # 已开播但标题未命中关键词过滤，跳过本场
    current_file: str = ""         # 当日落盘文件名
    host_index: int = 0            # 当前节点序号（从 1 展示）
    host_count: int = 0
    retries: int = 0               # 重连次数
    last_error: str = ""

    started_at: float = 0          # 任务启动时间
    live_start_str: str = ""       # 本场开播时间（B站 live_time 字符串）
    connected_at: float = 0        # 本次 WS 连接时间
    last_event_at: float = 0       # 最近一条弹幕/事件时间

    # 人气值（WS op=3 心跳应答，25s 粒度；平台加权指标，非独立人数）
    popularity_now: int = 0
    popularity_peak: int = 0

    # 房间观众（高能榜 onlineNum，25s 采样；有互动贡献的在线用户，非全量在线）
    audience_now: int = 0
    audience_peak: int = 0

    # 视频录制（附加功能；record_video 为该房间的独立开关，可在运行中动态切换）
    record_video: bool = False
    notify: bool = False               # 开播提醒订阅（浏览器系统通知）
    mail_notify: bool = False          # 开播邮件提醒（按直播间单独开关）
    # 房间级配置覆盖（None=跟随全局默认；与 config.Target 同名，ov_ 前缀避免与运行态混淆）
    ov_record_sc: bool | None = None
    ov_record_gifts: bool | None = None
    ov_record_guards: bool | None = None
    ov_record_moderation: bool | None = None
    ov_filter_pure_emoticon: bool | None = None
    ov_anonymize: bool | None = None
    ov_sanitize_text: bool | None = None
    ov_video_qn: int | None = None
    ov_llm_auto_analyze: bool | None = None
    video_active: bool = False        # 视频流是否正在落盘
    video_session: str = ""           # 场次文件名前缀 live_YYYYMMDD_HHMM
    video_file: str = ""              # 当前分段文件名
    video_bytes: int = 0              # 本场累计字节
    video_segments: int = 0           # 已写分段数（含当前）
    video_started_at: float = 0       # 本场起录 unix 时间
    video_qn: int = 0                 # 实际下发画质（qn）
    video_error: str = ""

    counters: dict = field(default_factory=lambda: {
        "danmaku": 0, "super_chat": 0, "gift": 0, "guard": 0,
        "emoticon_skipped": 0, "moderation": 0,
    })
    _rate_window: deque = field(default_factory=lambda: deque())
    # 房间观众原始采样（[ts, value]），最短 20 秒一点，最多 120 点供房间卡实时曲线
    _audience_samples: deque = field(default_factory=lambda: deque(maxlen=120))
    # 直播心电图 L1：滚动分钟桶（仅计数，不含弹幕文本），最多保留近 60 分钟，
    # 供 snapshot 下发给房间卡迷你 sparkline；轻量，不增加可感知 WS 流量
    _ecg_buckets: deque = field(default_factory=lambda: deque(maxlen=60))

    def _ecg_bucket(self, now: float | None = None) -> dict:
        """取（或新建）当前分钟桶；分钟切换时才追加，桶数上限 60。"""
        t = int((now or time.time()) // 60) * 60
        dq = self._ecg_buckets
        if dq and dq[-1]["t"] == t:
            return dq[-1]
        b = {"t": t, "dm": 0, "sc": 0, "gift": 0, "guard": 0,
             "pop": 0, "aud": 0}
        dq.append(b)
        return b

    def bump(self, kind: str, n: int = 1) -> None:
        """按 kind 累加计数并刷新最近事件时间。

        弹幕 / SC / 礼物额外进速率窗口与心电图桶，其余事件只计数。
        """
        self.counters[kind] = self.counters.get(kind, 0) + n
        self.last_event_at = time.time()
        if kind in ("danmaku", "super_chat", "gift", "guard"):
            self._rate_window.append(self.last_event_at)
            self._trim_rate()
            key = {"danmaku": "dm", "super_chat": "sc",
                   "gift": "gift", "guard": "guard"}[kind]
            self._ecg_bucket()[key] += n

    def _trim_rate(self) -> None:
        """丢掉速率窗口里超过 60 秒的记录。"""
        cutoff = time.time() - 60
        w = self._rate_window
        while w and w[0] < cutoff:
            w.popleft()

    @property
    def rate_per_min(self) -> int:
        """近 60 秒互动速率（弹幕 + SC + 礼物）。"""
        self._trim_rate()
        return len(self._rate_window)

    def update_popularity(self, value: int) -> None:
        """更新当前人气与峰值，并写入心电图桶。"""
        # <=1 视为无效：WS 心跳在现网固定回 1，HTTP 失败兜底也可能给 0
        if value <= 1:
            return
        self.popularity_now = value
        if value > self.popularity_peak:
            self.popularity_peak = value
        b = self._ecg_bucket()
        if value > b["pop"]:
            b["pop"] = value

    def update_audience(self, value: int, ts: float | None = None) -> None:
        """更新当前房间观众与峰值，并追加一个实时采样点。

        0 / 负数视为无效（接口失败或未开播），直接丢弃，避免曲线塌到 0。
        采样点最短间隔 20 秒：WS 推送很密时只更新末点，避免 120 点的窗口被压到几分钟。
        """
        if value <= 0:
            return
        self.audience_now = value
        if value > self.audience_peak:
            self.audience_peak = value
        now = ts or time.time()
        dq = self._audience_samples
        if not dq or now - dq[-1][0] >= 20:
            dq.append([int(now), int(value)])
        else:
            dq[-1][1] = int(value)
        b = self._ecg_bucket(now)
        if value > b["aud"]:
            b["aud"] = value

    def uptime_sec(self) -> int:
        """任务已运行秒数；未启动返回 0。"""
        return int(time.time() - self.started_at) if self.started_at else 0

    def live_sec(self) -> int:
        """本场直播已持续秒数（按主播开播时间算）。

        未开播或开播时间缺失返回 0；B站离线时可能给 0000-00-00 占位值，
        解析失败同样按 0 处理，避免把异常时间显示到卡片上。
        """
        if self.live_status != 1 or not self.live_start_str:
            return 0
        try:
            start = time.mktime(time.strptime(self.live_start_str,
                                             "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            return 0
        return max(0, int(time.time() - start))

    def conn_sec(self) -> int:
        """本次 WS 连接已持续秒数；未连接返回 0。"""
        return int(time.time() - self.connected_at) if self.connected_at else 0

    def video_reset(self) -> None:
        """一场视频录制结束后清空运行态（meta/ass 已落盘）。"""
        self.video_active = False
        self.video_session = ""
        self.video_file = ""
        self.video_bytes = 0
        self.video_segments = 0
        self.video_started_at = 0
        self.video_qn = 0
        self.video_error = ""

    def video_sec(self) -> int:
        """本场视频已录秒数；未在录返回 0。"""
        return int(time.time() - self.video_started_at) if self.video_started_at else 0

    def phase(self) -> str:
        """供前端展示的聚合相位。"""
        if not self.running:
            return "stopped"
        if self.title_filtered and not self.current_file:
            return "filtered"
        if self.connected:
            if self.live_status == 1:
                return "recording"
            return "connected_idle"
        if self.live_status == 1:
            return "connecting"
        return "waiting"

    def snapshot(self) -> dict:
        """打包给前端的房间状态快照（相位、计数器、心电图桶、覆盖项等）。"""
        return {
            "room_id": self.room_id,
            "vup": self.vup,
            "enabled": self.enabled,
            "running": self.running,
            "connected": self.connected,
            "phase": self.phase(),
            "live_status": self.live_status,
            "live_status_text": STATUS_TEXT.get(self.live_status, "未知"),
            "anchor_name": self.anchor_name,
            "title": self.title,
            "title_filtered": self.title_filtered,
            "current_file": self.current_file,
            "host_index": self.host_index,
            "host_count": self.host_count,
            "retries": self.retries,
            "last_error": self.last_error,
            "started_at": self.started_at,
            "connected_at": self.connected_at,
            "last_event_at": self.last_event_at,
            "uptime_sec": self.uptime_sec(),
            "live_sec": self.live_sec(),
            "conn_sec": self.conn_sec(),
            "rate_per_min": self.rate_per_min,
            "popularity_now": self.popularity_now,
            "popularity_peak": self.popularity_peak,
            "audience_now": self.audience_now,
            "audience_peak": self.audience_peak,
            "audience_samples": [list(p) for p in self._audience_samples],
            "ecg": {"window_min": 60,
                    "buckets": [dict(b) for b in self._ecg_buckets]},
            "record_video": self.record_video,
            "notify": self.notify,
            "mail_notify": self.mail_notify,
            "video_active": self.video_active,
            "video_session": self.video_session,
            "video_file": self.video_file,
            "video_bytes": self.video_bytes,
            "video_segments": self.video_segments,
            "video_started_at": self.video_started_at,
            "video_sec": self.video_sec(),
            "video_qn": self.video_qn,
            "video_error": self.video_error,
            "counters": dict(self.counters),
            "overrides": {
                "record_sc": self.ov_record_sc,
                "record_gifts": self.ov_record_gifts,
                "record_guards": self.ov_record_guards,
                "record_moderation": self.ov_record_moderation,
                "filter_pure_emoticon": self.ov_filter_pure_emoticon,
                "anonymize": self.ov_anonymize,
                "sanitize_text": self.ov_sanitize_text,
                "video_qn": self.ov_video_qn,
                "llm_auto_analyze": self.ov_llm_auto_analyze,
            },
        }
