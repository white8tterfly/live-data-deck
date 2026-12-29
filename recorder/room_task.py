"""单房间录制协程。

由 scripts/record_live_danmaku.py 实测版本重构而来，保留全部生产验证过的策略：
- 未开播不持有 WS（45s 轮询），开播才连，下播立刻断线释放账号并发名额
- host_list 多节点轮换；秒踢（<15s）指数退避 + 抖动；全节点秒踢熔断 60-90s
- getDanmuInfo -352 风控时重建指纹与 wbi key
- 错峰握手、应用层心跳 25s、ping_interval=None
- 懒落盘：仅 live_status==1 真实开播才建文件
- 房管拉黑/禁言事件回捞近 30 分钟被处置者弹幕 + 前 20 条语境（弱标签）
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import struct
import time
import zlib
from collections import deque
from dataclasses import replace
from datetime import datetime
from typing import Callable

import websockets

from . import filters as F
from . import gift_pb
from . import guard as guard_mod
from . import protocol as P
from . import storage
from .config import Settings
from .events import EventBus
from .models import RoomRuntime
from .session import LiveRoomSession
from .video_recorder import video_supervise

# 房管处置弱标签：滚动缓冲参数
RECENT_MAX_N = 5000
RECENT_WINDOW_SEC = 1800
CONTEXT_N = 20
EVENT_DEDUP_SEC = 600


def _effective_opts(rt: RoomRuntime, settings: Settings) -> dict:
    """合并房间级覆盖（rt.ov_*，None=跟随全局快照）后的事件开关。

    在每条 WS 消息分发前调用：房间设置经 PUT 改动后下一条消息即生效。
    """
    def eff(ov_name: str, setting_name: str) -> bool:
        v = getattr(rt, ov_name)
        return getattr(settings, setting_name) if v is None else v

    return {
        "record_sc": eff("ov_record_sc", "record_sc"),
        "record_gifts": eff("ov_record_gifts", "record_gifts"),
        "record_guards": eff("ov_record_guards", "record_guards"),
        "record_moderation": eff("ov_record_moderation", "record_moderation"),
        "filter_pure_emoticon": eff("ov_filter_pure_emoticon",
                                    "filter_pure_emoticon"),
        "anonymize": eff("ov_anonymize", "anonymize"),
        "sanitize_text": eff("ov_sanitize_text", "sanitize_text"),
    }


def _notify_live_start(rt: RoomRuntime, session: LiveRoomSession,
                       on_live_start: Callable[[RoomRuntime, LiveRoomSession], None]
                       | None,
                       bus: EventBus) -> None:
    """确认开播并落盘后回调开播提醒；回调异常吞掉，不影响录制。"""
    if on_live_start is None:
        return
    try:
        on_live_start(rt, session)
    except Exception as e:
        bus.log("warning",
                f"[{rt.vup}] 开播提醒回调失败：{type(e).__name__}: {e}",
                rt.room_id)


def _notify_live_end(rt: RoomRuntime,
                     on_live_end: Callable[[RoomRuntime, str], None] | None,
                     bus: EventBus) -> None:
    """自然下播收尾：把当天录制文件名交给回调，再清空运行态。

    只在确有录制文件时回调；回调异常必须吞掉，自动战报不能反向影响
    录制任务的收尾流程。
    """
    fname = rt.current_file
    rt.current_file = ""
    if not fname or on_live_end is None:
        return
    try:
        on_live_end(rt, fname)
    except Exception as e:
        bus.log("warning",
                f"[{rt.vup}] 自动战报触发失败：{type(e).__name__}: {e}",
                rt.room_id)


async def record_room(rt: RoomRuntime, settings: Settings,
                      bus: EventBus,
                      video_enabled: Callable[[], bool] | None = None,
                      title_keywords: Callable[[], str] | None = None,
                      on_live_end: Callable[[RoomRuntime, str], None] | None = None,
                      settings_provider: Callable[[], Settings] | None = None,
                      on_auth_invalid: Callable[[str], None] | None = None,
                      on_live_start: Callable[[RoomRuntime, LiveRoomSession], None]
                      | None = None
                      ) -> None:
    """录制一个房间，直到被 manager 取消。

    settings 为启动时快照；rt.ov_* 房间级覆盖由管理器随 PUT 动态更新，
    事件类开关每条消息实时解析，无需重启任务。
    video_enabled 返回全局视频开关的实时值，使设置页开关切换对运行中
    任务即时生效（正在直播立即起录）；不传则回退快照语义。
    title_keywords 返回标题关键词原文的实时值，空串=不过滤；未命中关键词的
    场次不连 WS、不落盘，命中后才开始录制。不传则回退快照语义。
    on_live_end 在主播正常下播、当天录制文件收尾后调用（房间, 文件名），
    由管理器决定是否生成自动战报；手动停止与服务退出不触发。
    on_auth_invalid 在登录身份失效并降级游客时调用一次，由管理器发邮件提醒。
    on_live_start 在确认开播并落盘后调用（房间, 会话），由管理器按直播间开关发开播邮件。
    """
    sessdata = settings.effective_sessdata()
    salt = settings.effective_salt()
    records_dir = settings.records_dir
    weak_dir = settings.weak_dir
    poll_sec = max(10, settings.offline_poll_sec)

    rt.running = True
    rt.started_at = time.time()
    session: LiveRoomSession | None = None
    video_task: asyncio.Task | None = None
    try:
        try:
            session = LiveRoomSession(rt.room_id, sessdata)
        except Exception as e:
            rt.last_error = f"初始化失败: {e}"
            bus.log("error", f"[{rt.vup}] 会话初始化失败: {e}", rt.room_id)
            return

        rt.anchor_name = session.anchor_name
        rt.live_status = session.live_status
        rt.title = session.title
        rt.live_start_str = session.live_start_str

        def _title_allowed() -> bool:
            """当前标题是否通过关键词过滤；实时读取配置，改关键词无需重启任务。"""
            raw = (title_keywords() if title_keywords is not None
                   else settings.title_include_keywords)
            return F.title_allowed(session.title, raw)

        bus.emit("room_state", rt.snapshot())
        bus.log("info",
                f"[{rt.vup}] room={session.real_room_id} "
                f"status={rt.live_status} title={session.title[:30]!r}"
                + ("" if sessdata else "（游客模式，稳定性可能较差）"),
                rt.room_id)

        def _maybe_degrade(reason: str) -> bool:
            """登录身份疑似失效时切游客身份继续录制；返回是否发生了降级。"""
            if session.uid == 0:
                return False
            try:
                new_uid = session.refresh_identity()
            except Exception:
                return False
            if new_uid != 0:
                return False
            try:
                session.degrade_to_guest()
            except Exception as ce:
                bus.log("warning",
                        f"[{rt.vup}] 切换游客身份时重建凭证失败：{ce}",
                        rt.room_id)
            bus.log("warning",
                    f"[{rt.vup}] {reason}，已切换游客身份继续录制；"
                    f"请重新扫码或更新 SESSDATA", rt.room_id)
            if on_auth_invalid is not None:
                try:
                    on_auth_invalid(reason)
                except Exception:
                    pass
            return True

        # 视频直录：与弹幕 WS 并联的独立协程，始终启动；
        # 协程内部按「全局实时开关 + 房间动态开关」门控，未开启时零网络开销
        video_task = asyncio.create_task(
            video_supervise(rt, session, settings, bus, global_on=video_enabled,
                            title_keywords=title_keywords,
                            settings_provider=settings_provider),
            name=f"video-{rt.room_id}")

        def _video_done(t: asyncio.Task) -> None:
            if t.cancelled():
                return
            if t.exception():
                bus.log("error",
                        f"[{rt.vup}] 视频录制协程异常退出: "
                        f"{type(t.exception()).__name__}: {t.exception()}",
                        rt.room_id)

        video_task.add_done_callback(_video_done)

        state: dict = {
            "recent": deque(maxlen=RECENT_MAX_N),  # (uid明文, rec)
            "recent_events": {},                    # uid明文 -> 上次处置 ts
        }
        if session.live_status == 1:
            rt.title_filtered = not _title_allowed()
            if rt.title_filtered:
                bus.log("info",
                        f"[{rt.vup}] 直播标题未命中关键词过滤，跳过本场："
                        f"{session.title[:40]!r}", rt.room_id)
            else:
                f = storage.ensure_out_file(session, rt, records_dir)
                if f:
                    bus.log("info",
                            f"[{rt.vup}] *** 开播落盘 *** {rt.current_file}",
                            rt.room_id)
                    _notify_live_start(rt, session, on_live_start, bus)

        retry = 0
        fast_fails = 0
        token, hosts, host_idx = None, [], 0
        while True:
            # 未开播 / 已开播但标题未命中关键词：都不持有 WS，轮询等待
            if session.live_status != 1 or (not rt.current_file
                                            and not _title_allowed()):
                # 兜底：WS 断开后靠轮询才发现已下播、漏收 PREPARING 时，
                # 仍需把当天文件收尾交给自动战报
                if rt.current_file:
                    rt.live_status = 0
                    _notify_live_end(rt, on_live_end, bus)
                rt.connected = False
                rt.title_filtered = (session.live_status == 1
                                     and not _title_allowed())
                started_filtered = rt.title_filtered
                last_skip_title = session.title if started_filtered else ""
                bus.emit("room_state", rt.snapshot())
                while (session.live_status != 1
                       or (not rt.current_file and not _title_allowed())):
                    await asyncio.sleep(poll_sec)
                    try:
                        session.refresh_info()
                    except Exception:
                        pass  # 查询失败保守不切换状态
                    if session.live_status == 1:
                        rt.title = session.title
                        rt.anchor_name = session.anchor_name
                        rt.live_start_str = session.live_start_str
                        if rt.current_file or _title_allowed():
                            rt.title_filtered = False
                            if started_filtered:
                                bus.log("info",
                                        f"[{rt.vup}] 标题已命中关键词过滤，"
                                        f"开始录制：{session.title[:30]!r}",
                                        rt.room_id)
                            else:
                                bus.log("info",
                                        f"[{rt.vup}] 轮询检测到开播："
                                        f"{session.title[:30]!r}", rt.room_id)
                            started_filtered = False
                        else:
                            rt.title_filtered = True
                            started_filtered = True
                            if session.title != last_skip_title:
                                last_skip_title = session.title
                                bus.log("info",
                                        f"[{rt.vup}] 直播标题未命中关键词过滤，"
                                        f"跳过本场：{session.title[:40]!r}",
                                        rt.room_id)
                    else:
                        rt.title_filtered = False
                        started_filtered = False
                        last_skip_title = ""
                rt.title_filtered = False
                bus.emit("room_state", rt.snapshot())
                token, hosts, host_idx = None, [], 0

            if token is None or host_idx >= len(hosts):
                # 熔断：上一轮全部节点秒踢（典型=在播数超出账号并发上限）
                if hosts and fast_fails >= len(hosts):
                    if _maybe_degrade("连续被 B 站节点秒踢，登录凭证可能已失效"):
                        token, hosts, host_idx = None, [], 0
                        retry, fast_fails = 0, 0
                        rt.retries = 0
                        bus.emit("room_state", rt.snapshot())
                        continue
                    cool = 60 + random.randint(0, 30)
                    bus.log("warning",
                            f"[{rt.vup}] 全部 {len(hosts)} 节点均秒踢，"
                            f"熔断冷却 {cool}s", rt.room_id)
                    await asyncio.sleep(cool)
                    fast_fails = 0
                try:
                    token, hosts = session.get_ws_info()
                    host_idx = 0
                    rt.host_count = len(hosts)
                    rt.last_error = ""
                except Exception as e:
                    msg = str(e)
                    rt.last_error = msg[:120]
                    if "-352" in msg:
                        bus.log("warning",
                                f"[{rt.vup}] getDanmuInfo -352 风控，"
                                f"重建签名凭证，60s 后重试", rt.room_id)
                        try:
                            session.refresh_credentials()
                        except Exception as ce:
                            bus.log("error",
                                    f"[{rt.vup}] 重建凭证失败: {ce}", rt.room_id)
                    else:
                        bus.log("error",
                                f"[{rt.vup}] getDanmuInfo 失败: {msg[:100]}，"
                                f"60s 后重试", rt.room_id)
                    token, hosts, host_idx = None, [], 0
                    retry += 1
                    rt.retries = retry
                    bus.emit("room_state", rt.snapshot())
                    await asyncio.sleep(60)
                    continue

            ws_url = hosts[host_idx % len(hosts)]
            connected_at = time.time()
            auth_failed = False
            state["close_requested"] = False
            exc: Exception | None = None
            rt.host_index = host_idx + 1
            try:
                async with websockets.connect(
                    ws_url, ping_interval=None,
                    origin="https://live.bilibili.com",
                    user_agent_header=None,
                    # 默认关闭握手要等对端回帧、超时才强关，B 站不回帧时任务取消会被
                    # 卡满 10s（期间停录接口不返回）；压到 1s，正常关闭仍是毫秒级
                    close_timeout=1,
                    additional_headers={
                        "User-Agent": P.HEADERS["User-Agent"],
                        "Cookie": session.ws_cookie_header(),
                    },
                ) as ws:
                    await ws.send(P.pack(7, session.auth_payload(token)))
                    # 重连后兜底刷新开播状态，漏掉 LIVE 事件也能补落盘
                    if not rt.current_file:
                        try:
                            session.refresh_info()
                            rt.live_status = session.live_status
                            rt.title = session.title
                            rt.live_start_str = session.live_start_str
                        except Exception:
                            pass
                        # 能走到连接说明本场已通过标题门控，不再二次判定
                        rt.title_filtered = False
                        f = storage.ensure_out_file(session, rt, records_dir)
                        if f:
                            _notify_live_start(rt, session, on_live_start, bus)
                    rt.connected = True
                    rt.connected_at = time.time()
                    bus.emit("room_state", rt.snapshot())
                    bus.log("info",
                            f"[{rt.vup}] WS 已连接"
                            f"（节点 {host_idx + 1}/{len(hosts)}）→ "
                            f"{rt.current_file or '（等待开播落盘）'}",
                            rt.room_id)

                    async def heartbeat() -> None:
                        """25s 一次应用层心跳；收到关闭请求就主动断开，释放并发名额。"""
                        while True:
                            await asyncio.sleep(P.HEARTBEAT_INTERVAL)
                            if state.get("close_requested"):
                                await ws.close()
                                return
                            await ws.send(P.pack(2))

                    async def pop_poll() -> None:
                        # 人气改走 HTTP（WS 心跳现网固定回 1）：连接后立即拉一次，
                        # 之后与心跳同节奏 25s；同步 httpx 调用放线程池避免阻塞事件循环
                        while True:
                            try:
                                info = await asyncio.to_thread(
                                    session.get_popularity)
                                _record_popularity(
                                    info, session, rt, bus, records_dir)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                            try:
                                aud = await asyncio.to_thread(
                                    session.get_audience)
                                _record_audience(aud, rt, bus, records_dir)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                            for _ in range(P.HEARTBEAT_INTERVAL):
                                if state.get("close_requested"):
                                    return
                                await asyncio.sleep(1)

                    hb = asyncio.create_task(heartbeat())
                    pp = asyncio.create_task(pop_poll())
                    buf = b""
                    try:
                        async for raw in ws:
                            if isinstance(raw, str):
                                raw = raw.encode()
                            buf += raw
                            # 每帧重新合并房间覆盖：设置改动无需重连即生效
                            opts = _effective_opts(rt, settings)
                            while len(buf) >= 16:
                                plen, _, protover, op, _ = struct.unpack(
                                    ">IHHII", buf[:16])
                                if len(buf) < plen:
                                    break
                                payload = buf[16:plen]
                                buf = buf[plen:]
                                if protover == 2 and op == 5:
                                    try:
                                        payload = zlib.decompress(payload)
                                    except zlib.error:
                                        continue
                                    p = 0
                                    while p + 16 <= len(payload):
                                        sub_plen = struct.unpack(
                                            ">I", payload[p:p + 4])[0]
                                        sub_op = struct.unpack(
                                            ">I", payload[p + 8:p + 12])[0]
                                        sub = payload[p + 16:p + sub_plen]
                                        p += sub_plen
                                        _handle_message(
                                            sub_op, sub, session, rt, state,
                                            bus, records_dir, weak_dir,
                                            salt, opts, on_live_end,
                                            on_live_start)
                                elif op == 5:
                                    _handle_message(
                                        op, payload, session, rt, state,
                                        bus, records_dir, weak_dir, salt, opts,
                                        on_live_end, on_live_start)
                                elif op == 8:
                                    reply = payload.decode(errors="replace")
                                    if '"code":0' not in reply:
                                        bus.log("warning",
                                                f"[{rt.vup}] auth 被拒: "
                                                f"{reply[:120]}", rt.room_id)
                                        auth_failed = True
                                        break
                            if auth_failed or state.get("close_requested"):
                                break
                    finally:
                        hb.cancel()
                        pp.cancel()
            except (websockets.exceptions.ConnectionClosed, OSError) as e:
                exc = e
            except Exception as e:  # 握手异常等：记录后按断线重连处理
                exc = e
                bus.log("warning",
                        f"[{rt.vup}] 连接异常: {type(e).__name__}: {str(e)[:80]}",
                        rt.room_id)

            # 统一重连决策
            lifetime = time.time() - connected_at
            rt.connected = False
            if state.get("close_requested"):
                # 下播主动断线：不算风控失败，丢弃旧 token，回到轮询
                token, hosts, host_idx = None, [], 0
                retry, fast_fails = 0, 0
                rt.retries = 0
                rt.current_file = ""
                bus.emit("room_state", rt.snapshot())
                bus.log("info",
                        f"[{rt.vup}] 已断线释放连接，回到开播轮询"
                        f"（{poll_sec}s/次）", rt.room_id)
                continue
            host_idx += 1
            if host_idx >= len(hosts):
                token = None
            if auth_failed or lifetime < 15:
                if auth_failed and _maybe_degrade("WS 认证被 B 站拒绝"):
                    token, hosts, host_idx = None, [], 0
                    retry, fast_fails = 0, 0
                    rt.retries = 0
                    bus.emit("room_state", rt.snapshot())
                    await asyncio.sleep(2)
                    continue
                retry += 1
                fast_fails += 1
                rt.retries = retry
                wait = min(10 * (2 ** min(retry - 1, 4)), 160) \
                    + random.randint(0, 5)
                code = getattr(exc, "code", "auth-reject" if auth_failed else "?")
                reason = getattr(exc, "reason", "") or ""
                bus.log("warning",
                        f"[{rt.vup}] 连接 {lifetime:.0f}s 即断"
                        f"（code={code} {str(reason)[:40]}），"
                        f"轮换节点，{wait}s 后重连", rt.room_id)
                bus.emit("room_state", rt.snapshot())
                await asyncio.sleep(wait)
            else:
                retry = 0
                fast_fails = 0
                rt.retries = 0
                bus.log("info",
                        f"[{rt.vup}] 连接断开（存活 {lifetime:.0f}s: "
                        f"{type(exc).__name__ if exc else '正常关闭'}），"
                        f"2s 后重连", rt.room_id)
                bus.emit("room_state", rt.snapshot())
                await asyncio.sleep(2)
    except asyncio.CancelledError:
        bus.log("info", f"[{rt.vup}] 录制任务已停止", rt.room_id)
        raise
    finally:
        # 先停视频协程（它仍在使用 session 的 httpx client），再关 session。
        # await 已取消的子任务会抛 CancelledError，它是 BaseException、suppress(Exception)
        # 拦不住，会从 finally 里抛出去把后面的运行态复位与推送整段跳过（房间就一直卡在
        # 「运行中」），故这里显式放行取消异常，保证收尾一定走到末尾
        if video_task and not video_task.done():
            video_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await video_task
        rt.running = False
        rt.connected = False
        rt.current_file = ""
        rt.title_filtered = False
        bus.emit("room_state", rt.snapshot())
        if session:
            session.close()


def _record_popularity(info: dict, session: LiveRoomSession, rt: RoomRuntime,
                       bus: EventBus, records_dir) -> None:
    """HTTP 轮询到人气后的统一处理：更新运行态、落盘、推送仪表盘。

    popularity 行可选带 watched（直播中的「累计看过」文案），供赛后战报使用。
    """
    pop = int(info.get("popularity") or 0)
    before = rt.popularity_now
    rt.update_popularity(pop)
    # 被脏值防护忽略（<=1）且此前无有效值时不产生噪声
    if rt.popularity_now == before and pop <= 1:
        return
    watched = str(info.get("watched") or "")
    if rt.current_file:
        rec = {"_type": "popularity", "ts": int(time.time()),
               "popularity": rt.popularity_now}
        if watched:
            rec["watched"] = watched
        try:
            with (records_dir / rt.vup / rt.current_file).open(
                    "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
    bus.emit("popularity", {
        "room_id": rt.room_id, "vup": rt.vup,
        "popularity": rt.popularity_now, "peak": rt.popularity_peak})


def _record_audience(value: int, rt: RoomRuntime, bus: EventBus,
                     records_dir) -> None:
    """房间观众采样的统一处理：更新运行态、落盘、推送仪表盘。

    无效值由 update_audience 丢弃；WS 推送与 HTTP 轮询可能短时间各来一次，
    只有运行态真的追加了新采样点（间隔 ≥20 秒）才写盘，避免曲线与文件重复。
    """
    if value <= 0:
        return
    prev_ts = int(rt._audience_samples[-1][0]) if rt._audience_samples else 0
    prev_peak = rt.audience_peak
    rt.update_audience(value)
    now = int(time.time())
    cur_ts = int(rt._audience_samples[-1][0]) if rt._audience_samples else 0
    # 新采样点要落盘；峰值在两次采样之间刷新时也必须补一条，
    # 否则战报峰值会小于界面峰值（运行态峰值涨了但文件没记住）。
    if (cur_ts != prev_ts or rt.audience_peak > prev_peak) and rt.current_file:
        rec = {"_type": "audience", "ts": now,
               "audience": rt.audience_now}
        try:
            with (records_dir / rt.vup / rt.current_file).open(
                    "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
    bus.emit("audience", {
        "room_id": rt.room_id, "vup": rt.vup,
        "audience": rt.audience_now, "peak": rt.audience_peak})


def _handle_message(op: int, payload: bytes, session: LiveRoomSession,
                    rt: RoomRuntime, state: dict, bus: EventBus,
                    records_dir, weak_dir, salt: str, opts: dict,
                    on_live_end: Callable[[RoomRuntime, str], None] | None = None,
                    on_live_start: Callable[[RoomRuntime, LiveRoomSession], None]
                    | None = None
                    ) -> None:
    """处理一条 WS 业务消息：弹幕 / SC / 礼物 / 开播下播 / 房管处置，其余忽略。

    opts 是每条消息现算出的房间级事件开关，设置改动下一条即生效。
    """
    # op=3（心跳应答）现网固定回 1，不再含人气；人气改由 HTTP 轮询，见 pop_poll
    if op != 5:
        return
    try:
        msg = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    cmd = (msg.get("cmd") or "").split(":")[0]

    if cmd == "DANMU_MSG":
        info = msg.get("info", [])
        if len(info) < 3:
            return
        raw_text = info[1] or ""
        text = F.sanitize_text(raw_text) if opts["sanitize_text"] \
            else (raw_text or "").strip()
        if not text:
            return
        if opts["filter_pure_emoticon"] and F.is_pure_emoticon(text):
            rt.counters["emoticon_skipped"] = \
                rt.counters.get("emoticon_skipped", 0) + 1
            return
        user = info[2] if len(info) > 2 else []
        uid = user[0] if user else 0
        uname = user[1] if len(user) > 1 else ""
        medal = info[3] if len(info) > 3 else []
        mode = 1
        color = 0
        font_size = 0
        if isinstance(info[0], (list, tuple)) and len(info[0]) > 1:
            mode = info[0][1]
            # info[0]: [时间戳ms, 模式(1滚/4底/5顶), 字号, 颜色十进制 0xRRGGBB, ...]
            if len(info[0]) > 2:
                try:
                    font_size = int(info[0][2] or 0)
                except (TypeError, ValueError):
                    font_size = 0
            if len(info[0]) > 3:
                try:
                    color = int(info[0][3] or 0)
                except (TypeError, ValueError):
                    color = 0
        rec = {
            "_type": "danmaku",
            "text": text,
            "uid_anon": (F.anon_id(uid, salt) if uid and opts["anonymize"]
                         else (str(uid) if uid else "")),
            "uname_anon": (F.anon_name(uname) if opts["anonymize"] else uname),
            "medal": ({"name": medal[1], "level": medal[0]}
                      if len(medal) >= 2 else None),
            "ts": int(time.time()),
            "mode": mode,
        }
        if color > 0:
            rec["color"] = color      # 弹幕原色（ASS 渲染用；老文件无此键=白字）
        if font_size > 0:
            rec["fontsize"] = font_size
        state["recent"].append((uid, rec))
        out_file = storage.ensure_out_file(session, rt, records_dir)
        if out_file:
            storage.append_record(out_file, rec, rt, "danmaku")
            bus.emit("danmaku", {
                "kind": "danmaku", "room_id": rt.room_id, "vup": rt.vup,
                "text": text, "uname": rec["uname_anon"],
                "medal": rec["medal"], "ts": rec["ts"],
            })

    elif cmd == "SUPER_CHAT_MESSAGE":
        if not opts["record_sc"]:
            return
        d = msg.get("data", {})
        uid = d.get("uid", 0)
        uname = d.get("user_info", {}).get("uname", "")
        raw_msg = d.get("message", "")
        text = F.sanitize_text(raw_msg) if opts["sanitize_text"] \
            else (raw_msg or "").strip()
        rec = {
            "_type": "super_chat",
            "text": text,
            "uid_anon": (F.anon_id(uid, salt) if uid and opts["anonymize"]
                         else (str(uid) if uid else "")),
            "uname_anon": (F.anon_name(uname) if opts["anonymize"] else uname),
            "price_rmb": d.get("price", 0),
            "ts": int(time.time()),
        }
        # ASS SC 卡片渲染所需：停留秒数与 B 站下发的等级配色（#RRGGBB 字符串）；
        # 老文件无这些键时渲染走「金额内建等级色 + 10s」兜底
        try:
            sc_time = int(d.get("time") or 0)
        except (TypeError, ValueError):
            sc_time = 0
        if sc_time > 0:
            rec["sc_time"] = min(sc_time, 300)
        for _k, _field in (("sc_bg", "background_bottom_color"),
                           ("sc_fg", "content_color"),
                           ("sc_price_color", "background_price_color")):
            _v = d.get(_field)
            if isinstance(_v, str) and re.match(r"^#[0-9a-fA-F]{6}$", _v.strip()):
                rec[_k] = _v.strip().upper()
        out_file = storage.ensure_out_file(session, rt, records_dir)
        if out_file:
            storage.append_record(out_file, rec, rt, "super_chat")
            bus.emit("danmaku", {
                "kind": "super_chat", "room_id": rt.room_id, "vup": rt.vup,
                "text": text, "uname": rec["uname_anon"],
                "price": rec["price_rmb"], "ts": rec["ts"],
            })

    elif cmd in ("SEND_GIFT_V2", "SEND_GIFT"):
        if not opts["record_gifts"]:
            return
        # V2 的正文是 data.pb 里的 base64 protobuf，经典 SEND_GIFT 才是 JSON；
        # 两种都交给 gift_pb 归一化，一条消息可能带多份礼物明细
        gifts = gift_pb.decode_gift_data(msg.get("data") or {})
        if not gifts:
            return
        out_file = storage.ensure_out_file(session, rt, records_dir)
        if not out_file:
            return
        for g in gifts:
            uid = g["uid"]
            rec = {
                "_type": "gift",
                "uid_anon": (F.anon_id(uid, salt) if uid and opts["anonymize"]
                             else (str(uid) if uid else "")),
                "uname_anon": (F.anon_name(g["uname"])
                               if opts["anonymize"] else g["uname"]),
                "gift_id": g["gift_id"],
                "gift_name": g["gift_name"],
                "num": g["num"],
                # 金瓜子计费：gold=付费(1000=¥1)，silver=免费礼物不计营收
                "coin_type": g["coin_type"],
                "total_coin": g["total_coin"],
                "discount_price": g["discount_price"],
                "ts": g["timestamp"] or int(time.time()),
            }
            storage.append_record(out_file, rec, rt, "gift")
            bus.emit("danmaku", {
                "kind": "gift", "room_id": rt.room_id, "vup": rt.vup,
                "text": f"赠送 {rec['gift_name']} x{rec['num']}",
                "ts": rec["ts"],
            })

    elif cmd == "GUARD_BUY":
        if not opts.get("record_guards", True):
            return
        guard = guard_mod.decode_guard_data(msg.get("data") or {})
        if not guard:
            return
        uid = guard["uid"]
        rec = {
            "_type": "guard",
            "uid_anon": (F.anon_id(uid, salt) if uid and opts["anonymize"]
                         else (str(uid) if uid else "")),
            "uname_anon": (F.anon_name(guard["uname"])
                           if opts["anonymize"] else guard["uname"]),
            "guard_level": guard["guard_level"],
            "guard_name": guard["guard_name"],
            "num": guard["num"],
            "price": guard["price"],
            "total_coin": guard["total_coin"],
            "ts": int(time.time()),
        }
        out_file = storage.ensure_out_file(session, rt, records_dir)
        if out_file:
            storage.append_record(out_file, rec, rt, "guard")
            bus.emit("danmaku", {
                "kind": "guard", "room_id": rt.room_id, "vup": rt.vup,
                "text": f"开通 {rec['guard_name']} x{rec['num']}",
                "uname": rec["uname_anon"],
                "price": round(rec["total_coin"] / 1000, 2),
                "ts": rec["ts"],
            })

    elif cmd == "LIVE":
        rt.live_status = 1
        rt.title_filtered = False
        session.live_status = 1
        bus.log("info",
                f"[{rt.vup}] *** 开播事件 *** "
                f"{datetime.now().strftime('%H:%M:%S')}", rt.room_id)
        f = storage.ensure_out_file(session, rt, records_dir)
        rt.live_start_str = session.live_start_str
        if f:
            bus.emit("room_state", rt.snapshot())
            _notify_live_start(rt, session, on_live_start, bus)

    elif cmd == "PREPARING":
        rt.live_status = 0
        rt.title_filtered = False
        session.live_status = 0
        state["close_requested"] = True  # 通知心跳关闭 WS，释放并发名额
        bus.log("info",
                f"[{rt.vup}] --- 下播事件，主动断线 --- "
                f"{datetime.now().strftime('%H:%M:%S')}", rt.room_id)
        _notify_live_end(rt, on_live_end, bus)

    elif cmd == "ONLINE_RANK_COUNT":
        # 高能榜人数推送：和网页端「房间观众」同源，作为 25 秒 HTTP 采样的加速路径
        try:
            count = int((msg.get("data") or {}).get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        _record_audience(count, rt, bus, records_dir)

    elif cmd in ("ROOM_BLOCK_MSG", "ROOM_SILENT_USER_TO"):
        if opts["record_moderation"]:
            _handle_moderation(cmd, msg, session, rt, state, bus,
                               weak_dir, salt)


def _handle_moderation(cmd: str, msg: dict, session: LiveRoomSession,
                       rt: RoomRuntime, state: dict, bus: EventBus,
                       weak_dir, salt: str) -> None:
    """房管拉黑/禁言 → 回捞被处置者近 30 分钟弹幕 + 前 20 条语境。"""
    now = int(time.time())
    d = msg.get("data") or {}
    if not isinstance(d, dict):
        return
    uid = d.get("uid") or d.get("target_id") or 0
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return
    if not uid:
        return
    last = state["recent_events"].get(uid, 0)
    if now - last < EVENT_DEDUP_SEC:
        return
    state["recent_events"][uid] = now

    recent: deque = state["recent"]
    suspect, context = [], []
    for u, rec in recent:
        if now - rec.get("ts", 0) > RECENT_WINDOW_SEC:
            continue
        context.append(rec)
        if u == uid:
            suspect.append(rec)
    context = context[-CONTEXT_N:]

    raw = {k: v for k, v in d.items()
           if k not in ("uid", "uname", "face", "tail_icon", "uinfo")}
    event_name = "房管拉黑" if cmd == "ROOM_BLOCK_MSG" else "房管禁言"
    event_rec = {
        "_type": "moderation_event",
        "event": cmd,
        "event_name": event_name,
        "room_id": session.real_room_id,
        "vup": rt.vup,
        "uid_anon": F.anon_id(uid, salt),
        "uname_anon": F.anon_name(d.get("uname", "")),
        "ts": now,
        "suspect_danmaku": suspect,
        "context_before": context,
        "event_meta": raw,
        "weak_label_note": "房管处置弱标签，非金标准；suspect 可能为空（秒封/超窗）",
    }
    try:
        out_file = storage.append_moderation(weak_dir / rt.vup, rt.vup, event_rec)
    except OSError as e:
        bus.log("error", f"[{rt.vup}] 弱标签落盘失败: {e}", rt.room_id)
        return
    rt.bump("moderation")
    bus.log("warning",
            f"[{rt.vup}] !!! {event_name} "
            f"({event_rec['uid_anon'][:8]}) 回捞 {len(suspect)} 条 "
            f"→ {out_file.name}", rt.room_id)
    bus.emit("moderation", {
        "room_id": rt.room_id, "vup": rt.vup,
        "event_name": event_name, "suspect_count": len(suspect),
        "ts": now,
    })
