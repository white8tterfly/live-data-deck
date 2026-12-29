"""多房间录制任务管理器。

- 动态增删房间任务（无需重启进程，区别于旧版一次性脚本）
- 聚合运行时状态，每 5s 广播一次快照给 Web 端
- 全部关播 N 分钟自动停止（idle watchdog，60s 轮询，查询失败保守视为在播）
- SESSDATA 更新后自动滚动重启运行中的房间任务
"""
from __future__ import annotations

import asyncio
import locale
import os
import re
import subprocess
import time
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import httpx

from . import __version__
from . import activity
from . import protocol as P
from .config import Settings, SettingsStore, Target, TargetStore
from .events import EventBus
from .models import RoomRuntime
from .notify import LiveMailNotifier, LoginAlertNotifier, live_session_key
from .room_task import record_room
from .session import verify_sessdata
from .startup import no_window_kwargs
from .theme import ThemeStore

SNAPSHOT_INTERVAL = 5
START_STAGGER_SEC = 2.5     # 错峰启动，避免多房间同秒握手触发账号级风控
WATCHDOG_POLL_SEC = 60
LOGIN_CHECK_INTERVAL = 300  # 登录状态巡检间隔（秒）
LOGIN_CHECK_DELAY = 5       # 服务启动后稍等再开始首次巡检
_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
AUTO_REPORT_SETTLE_SEC = 2   # 下播后稍等，确保最后几条写入与 WS 关闭完成再读文件
REPORT_HOOK_TIMEOUT_SEC = 1800   # 战报后置命令最长执行 30 分钟，超时只告警


def _safe_filename_part(text: str) -> str:
    """把主播名变成 Windows 可用的文件名片段；非法字符换下划线并截断。"""
    s = _INVALID_FILENAME_CHARS.sub("_", str(text or "")).strip().rstrip(".")
    return s[:60]


def _render_hook_command(template: str, png_path) -> str:
    """把命令模板里的 {png} 换成战报绝对路径；其余内容原样保留。"""
    return template.replace("{png}", str(png_path))


def _decode_hook_output(raw: bytes | None) -> str:
    """解码战报脚本的 stdout / stderr。

    脚本输出编码并不统一：新工具多写 UTF-8，cmd 内建命令走系统控制台代码页。
    先按 UTF-8 严格解码，失败再退回系统本地编码，最后用替换字符兜底，
    避免把一种编码的字节按另一种解码成乱码。
    """
    if not raw:
        return ""
    encodings = ["utf-8"]
    local = locale.getpreferredencoding(False) or "mbcs"
    if local.lower().replace("-", "") not in ("utf8", "utf8sig"):
        encodings.append(local)
    for enc in encodings:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


class RecorderManager:
    """多房间录制任务的管理者：房间增删、录制控制、设置热更新与状态聚合。"""

    def __init__(self) -> None:
        self.bus = EventBus()
        self.settings_store = SettingsStore()
        self.target_store = TargetStore()
        self.theme_store = ThemeStore()
        from . import theme as theme_mod
        self.animated_theme_store = ThemeStore(
            theme_mod.ANIMATED_THEME_FILE, animated=True)
        self.settings: Settings = self.settings_store.settings
        self.tasks: dict[int, asyncio.Task] = {}
        self.runtimes: dict[int, RoomRuntime] = {}
        self._snapshot_task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._bg_stagger: set[asyncio.Task] = set()
        self._bg_reports: set[asyncio.Task] = set()
        self._bg_alerts: set[asyncio.Task] = set()
        self._login_watch_task: asyncio.Task | None = None
        self.login_alert = LoginAlertNotifier()
        self.live_mail = LiveMailNotifier(
            self.settings.data_path() / ".live_mail_state.json")
        self._last_live_end = 0.0
        self.started_at = 0.0

    # 生命周期
    async def start(self) -> None:
        """起事件总线与快照循环；auto_start 打开且已有房间时自动开录。"""
        self.started_at = time.time()
        await self.bus.start()
        try:
            self.bus.configure_log_file(self.settings.log_path())
        except OSError as e:
            # 日志落盘失败不阻断服务（页面内存日志仍可用）
            print(f"[manager] 日志目录初始化失败：{e}", flush=True)
        for t in self.target_store.targets:
            self.runtimes[t.room_id] = self._make_rt(t)
        self._snapshot_task = asyncio.create_task(self._snapshot_loop())
        self._login_watch_task = asyncio.create_task(self._login_watch_loop())
        if self.settings.auto_start and self.target_store.targets:
            asyncio.create_task(self._start_all())
            self.bus.log("info", "服务启动，自动开始录制已启用的房间")

    async def shutdown(self) -> None:
        """停掉全部录制任务，等待切片收尾，再关闭快照循环与事件总线。"""
        await self.stop_all()
        from .video_recorder import drain_auto_clips
        await drain_auto_clips(self.bus)
        if self._snapshot_task:
            self._snapshot_task.cancel()
        if self._login_watch_task:
            self._login_watch_task.cancel()
        await self.bus.stop()

    def _make_rt(self, t: Target) -> RoomRuntime:
        rt = RoomRuntime(room_id=t.room_id, vup=t.vup, enabled=t.enabled)
        rt.record_video = t.record_video
        rt.notify = t.notify
        rt.mail_notify = t.mail_notify
        self._apply_overrides(rt, t)
        return rt

    @staticmethod
    def _apply_overrides(rt: RoomRuntime, t: Target) -> None:
        """把 Target 的房间级覆盖项同步到运行时（None=跟随全局）。"""
        rt.ov_record_sc = t.record_sc
        rt.ov_record_gifts = t.record_gifts
        rt.ov_record_guards = t.record_guards
        rt.ov_record_moderation = t.record_moderation
        rt.ov_filter_pure_emoticon = t.filter_pure_emoticon
        rt.ov_anonymize = t.anonymize
        rt.ov_sanitize_text = t.sanitize_text
        rt.ov_video_qn = t.video_qn
        rt.ov_llm_auto_analyze = t.llm_auto_analyze

    async def _snapshot_loop(self) -> None:
        """每 5s 向所有前端广播一次聚合状态。"""
        while True:
            await asyncio.sleep(SNAPSHOT_INTERVAL)
            self.bus.emit("state", self.snapshot())

    # 房间 CRUD
    async def add_target(self, room_id: int, vup: str,
                         enabled: bool = True, persist: bool = True,
                         autostart: bool = True,
                         record_video: bool = False,
                         notify: bool = False,
                         mail_notify: bool = False) -> Target:
        """新增一个房间，默认持久化并在启用时立即开录；房间已存在时抛 ValueError。"""
        if room_id in self.runtimes:
            raise ValueError(f"房间 {room_id} 已存在")
        if persist:
            t = self.target_store.add(room_id, vup, enabled,
                                      record_video=record_video,
                                      notify=notify,
                                      mail_notify=mail_notify)
        else:
            t = Target(room_id=room_id, vup=vup or f"room_{room_id}",
                       enabled=enabled, record_video=record_video,
                       notify=notify, mail_notify=mail_notify)
        self.runtimes[room_id] = self._make_rt(t)
        self.bus.log("info", f"已添加房间 {room_id}（{t.vup}）")
        if autostart and t.enabled:
            await self.start_room(room_id)
        return t

    async def add_targets_bulk(
        self, pairs: list[tuple[int, str]], enabled: bool = True
    ) -> tuple[list[Target], list[int], list[int]]:
        """批量导入房间并错峰启动（关注列表一键导入用）。

        返回 (新增目标, 跳过的 room_id, 实际启动的 room_id)。
        """
        new, skipped = self.target_store.bulk_add(pairs, enabled)
        for t in new:
            self.runtimes[t.room_id] = self._make_rt(t)
        if new:
            self.bus.log("info",
                         f"批量导入 {len(new)} 个房间"
                         f"（跳过已存在 {len(skipped)} 个）")
        # 错峰启动放到后台：一次导入几十上百间时，不能让 HTTP 请求阻塞数分钟
        todo = [t.room_id for t in new if enabled and t.enabled]
        if todo:
            task = asyncio.create_task(self._stagger_start(todo))
            self._bg_stagger.add(task)
            task.add_done_callback(self._bg_stagger.discard)
        self.bus.emit("state", self.snapshot())
        return new, skipped, []

    async def _stagger_start(self, room_ids: list[int]) -> None:
        """后台按 START_STAGGER_SEC 间隔逐个启动导入的房间。"""
        for i, rid in enumerate(room_ids):
            if i:
                await asyncio.sleep(START_STAGGER_SEC)
            try:
                if not self.is_running(rid):
                    await self.start_room(rid)
            except Exception as e:
                self.bus.log("error", f"房间 {rid} 启动失败：{e}")

    async def update_target(self, room_id: int, vup: str | None = None,
                            enabled: bool | None = None,
                            record_video: bool | None = None,
                            notify: bool | None = None,
                            mail_notify: bool | None = None,
                            overrides: dict | None = None) -> Target:
        """更新房间配置；运行中的任务同步热更新（视频开关、事件开关等即时生效）。"""
        t = self.target_store.update(room_id, vup, enabled,
                                     record_video=record_video,
                                     notify=notify, mail_notify=mail_notify,
                                     overrides=overrides)
        rt = self.runtimes.get(room_id)
        if rt:
            rt.vup = t.vup
            rt.enabled = t.enabled
            # 房间级视频开关：运行中动态生效，正在直播最迟 2s 起录
            if record_video is not None:
                rt.record_video = t.record_video
                if not t.record_video:
                    self.bus.log(
                        "info",
                        f"房间 {rt.vup} 视频录制已关闭"
                        f"（正在录制的场次结束后停止，之后不再自动起录）",
                        room_id)
                elif not self.settings.video_enabled:
                    self.bus.log(
                        "info",
                        f"房间 {rt.vup} 已勾选视频录制；请在设置页开启全局视频开关"
                        f"（开启后正在直播立即起录，未开播则开播自动起录）",
                        room_id)
                else:
                    self.bus.log(
                        "info",
                        f"房间 {rt.vup} 视频录制已开启"
                        f"（正在直播立即起录，未开播则开播自动起录）",
                        room_id)
            if notify is not None:
                rt.notify = t.notify
            if mail_notify is not None:
                rt.mail_notify = t.mail_notify
            if overrides is not None:
                # 弹幕事件类覆盖由 room_task 每条消息实时读取，立即生效；
                # 画质在下次取流/重连生效；AI 自动解读在下一场结束判定时生效
                self._apply_overrides(rt, t)
                self.bus.log("info",
                             f"房间 {rt.vup} 的房间级录制配置已更新"
                             f"（事件开关立即生效，画质下次取流生效）", room_id)
        self.bus.emit("room_state", rt.snapshot() if rt else {})
        return t

    async def remove_target(self, room_id: int) -> None:
        """停止并删除一个房间。"""
        await self.stop_room(room_id)
        self.target_store.remove(room_id)
        self.runtimes.pop(room_id, None)
        self.bus.log("info", f"已删除房间 {room_id}")
        # 删除后立即广播一次聚合状态：前端靠 state 快照重渲染房间表与仪表盘，
        # 不发这条就得等下一个 5s 周期快照，页面表现为「删了要过几秒才消失」
        self.bus.emit("state", self.snapshot())

    # 录制控制
    def is_running(self, room_id: int) -> bool:
        """房间任务是否在运行（任务存在且未结束）。"""
        tk = self.tasks.get(room_id)
        return bool(tk and not tk.done())

    async def start_room(self, room_id: int) -> None:
        """启动一个房间的录制任务；已在运行则直接返回。"""
        if activity.maintenance():
            raise RuntimeError("即将升级，请稍后再试")
        rt = self.runtimes.get(room_id)
        if not rt:
            raise KeyError(f"房间 {room_id} 不存在")
        if self.is_running(room_id):
            return
        rt.enabled = True
        # 每个任务持有设置快照：任务运行期间一般配置不受后续变更影响；
        # 但视频全局开关通过 provider 实时读取，设置页切换即时生效
        snap = replace(self.settings)
        task = asyncio.create_task(
            record_room(rt, snap, self.bus,
                        video_enabled=lambda: self.settings.video_enabled,
                        title_keywords=lambda: self.settings.title_include_keywords,
                        on_live_end=self._schedule_auto_report,
                        settings_provider=lambda: self.settings,
                        on_auth_invalid=self._schedule_login_alert,
                        on_live_start=self._schedule_live_mail),
            name=f"record-{room_id}")
        self.tasks[room_id] = task
        self.bus.emit("room_state", rt.snapshot())

        def _on_done(t: asyncio.Task) -> None:
            if t.cancelled():
                return
            if t.exception():
                self.bus.log("error",
                             f"[{rt.vup}] 录制任务异常退出: "
                             f"{type(t.exception()).__name__}: {t.exception()}",
                             room_id)

        task.add_done_callback(_on_done)

    # 自动战报
    def _schedule_auto_report(self, rt: RoomRuntime, fname: str) -> None:
        """自然下播回调：开关实时开启时起一个后台任务生成战报。

        由录制协程的消息处理同步调用，这里只做一次轻量判断与建任务，
        真正的读文件 / 渲染放线程池，避免卡住 WS 收尾。
        """
        self._last_live_end = time.monotonic()
        if not (self.settings.auto_report or self.settings.auto_animated_report
                or self.settings.auto_animated_mp4):
            return
        if self.settings.auto_report:
            task = asyncio.create_task(self._generate_auto_report(rt, fname))
            self._bg_reports.add(task)
            task.add_done_callback(self._bg_reports.discard)
        if self.settings.auto_animated_report:
            kwargs = {"include_mp4": True} if self.settings.auto_animated_mp4 else {}
            task = asyncio.create_task(
                self._generate_auto_animated_report(rt, fname, **kwargs))
            self._bg_reports.add(task)
            task.add_done_callback(self._bg_reports.discard)
        elif self.settings.auto_animated_mp4:
            task = asyncio.create_task(self._generate_auto_animated_mp4(rt, fname))
            self._bg_reports.add(task)
            task.add_done_callback(self._bg_reports.discard)

    async def _generate_auto_report(self, rt: RoomRuntime, fname: str) -> None:
        """把本场录制文件渲染成 PNG 存到战报目录；任何失败只写日志不抛。"""
        src = self.settings.records_dir / rt.vup / fname
        # 稍等再读：让最后几条消息落盘、WS 关闭完成，避免读到半行/漏尾
        await asyncio.sleep(AUTO_REPORT_SETTLE_SEC)
        try:
            size = src.stat().st_size
        except OSError:
            size = 0
        if size <= 0:
            self.bus.log("warning",
                         f"[{rt.vup}] 自动战报跳过：录制文件不存在或为空"
                         f"（{src}）", rt.room_id)
            return
        out_dir = self.settings.report_path()
        safe_vup = _safe_filename_part(rt.vup) or f"room_{rt.room_id}"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = out_dir / f"report_{safe_vup}_{stamp}.png"
        n = 2
        while out.exists():
            out = out_dir / f"report_{safe_vup}_{stamp}_{n}.png"
            n += 1

        theme = self.theme_store.theme

        def gen() -> None:
            # 延迟导入：战报依赖 Pillow，且与录制主链路解耦
            from . import report as report_mod
            s = report_mod.summarize_file(src)
            report_mod.enrich_online(s, self.settings.effective_sessdata())
            report_mod.render_png(s, out_path=out, theme=theme)

        try:
            await asyncio.to_thread(gen)
        except Exception as e:
            self.bus.log("warning",
                         f"[{rt.vup}] 自动战报生成失败："
                         f"{type(e).__name__}: {str(e)[:120]}", rt.room_id)
            return
        self.bus.log("info", f"[{rt.vup}] 战报已自动生成：{out}", rt.room_id)
        await self._run_report_hook(rt, out)

    async def _generate_auto_animated_report(self, rt: RoomRuntime, fname: str,
                                            *, include_mp4: bool = False) -> None:
        """下播后生成动态 HTML；可选复用同一输入继续出 MP4，失败彼此隔离。"""
        src = self.settings.records_dir / rt.vup / fname
        await asyncio.sleep(AUTO_REPORT_SETTLE_SEC)
        out: Path | None = None
        try:
            if src.stat().st_size <= 0:
                self.bus.log("warning",
                             f"[{rt.vup}] 动态战报跳过：录制文件不存在或为空（{src}）",
                             rt.room_id)
                return
            out = self._new_animated_output(rt, "html")
            theme = self.animated_theme_store.theme

            def gen() -> None:
                from . import animated_report as animated_mod
                from . import report as report_mod

                summary = report_mod.summarize_file(src)
                report_mod.enrich_online(summary, self.settings.effective_sessdata())
                html = animated_mod.render_html(summary, theme)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(html)

            await asyncio.to_thread(gen)
        except Exception as e:
            self.bus.log("warning",
                         f"[{rt.vup}] 动态战报生成失败："
                         f"{type(e).__name__}: {str(e)[:120]}", rt.room_id)
            if include_mp4:
                # HTML 与 MP4 的失败不能互相连坐；MP4 会重新生成临时输入。
                await self._generate_auto_animated_mp4(rt, fname)
            return
        self.bus.log("info", f"[{rt.vup}] 动态战报已自动生成：{out}", rt.room_id)
        await self._run_report_hook(rt, out, animated=True)
        if include_mp4:
            mp4 = self._new_animated_output(rt, "mp4", stem=out.stem)
            await self._render_auto_mp4(rt, out, mp4)

    async def _generate_auto_animated_mp4(self, rt: RoomRuntime, fname: str) -> None:
        """只开 MP4 时生成临时 HTML，出片后清理中间文件。"""
        src = self.settings.records_dir / rt.vup / fname
        await asyncio.sleep(AUTO_REPORT_SETTLE_SEC)
        temp_html: Path | None = None
        try:
            if src.stat().st_size <= 0:
                self.bus.log("warning",
                             f"[{rt.vup}] 动态 MP4 跳过：录制文件不存在或为空（{src}）",
                             rt.room_id)
                return
            out = self._new_animated_output(rt, "mp4")
            theme = self.animated_theme_store.theme

            def gen_html() -> Path:
                import tempfile

                from . import animated_report as animated_mod
                from . import report as report_mod

                summary = report_mod.summarize_file(src)
                report_mod.enrich_online(summary, self.settings.effective_sessdata())
                html = animated_mod.render_html(summary, theme)
                fd, name = tempfile.mkstemp(prefix="ldd-auto-arp-", suffix=".html")
                path = Path(name)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(html)
                return path

            temp_html = await asyncio.to_thread(gen_html)
            await self._render_auto_mp4(rt, temp_html, out)
        except Exception as e:
            self.bus.log("warning",
                         f"[{rt.vup}] 动态 MP4 生成失败："
                         f"{type(e).__name__}: {str(e)[:160]}", rt.room_id)
        finally:
            if temp_html is not None:
                try:
                    temp_html.unlink()
                except OSError:
                    pass

    def _new_animated_output(self, rt: RoomRuntime, ext: str,
                             *, stem: str | None = None) -> Path:
        """生成不覆盖旧产物的动态战报路径；调用方负责创建目录。"""
        out_dir = self.settings.animated_report_path()
        safe_vup = _safe_filename_part(rt.vup) or f"room_{rt.room_id}"
        base = stem or f"animated_{safe_vup}_{datetime.now():%Y%m%d_%H%M%S}"
        out = out_dir / f"{base}.{ext}"
        n = 2
        # 时间戳 + 短随机串避免多房间同名主播或并发任务同时选中同一路径。
        suffix = datetime.now().strftime("%H%M%S") + f"_{uuid.uuid4().hex[:6]}"
        while out.exists():
            out = out_dir / f"{base}_{suffix}_{n}.{ext}"
            n += 1
        return out

    async def _render_auto_mp4(self, rt: RoomRuntime, html: Path, out: Path) -> None:
        """在线程中执行 MP4 渲染；进度只写日志，异常不抛给录制协程。"""
        from . import animated_video

        last_log = [0.0]

        def progress(done: int, total: int) -> None:
            now = time.monotonic()
            if now - last_log[0] >= 15 or done == total:
                last_log[0] = now
                self.bus.log("info",
                             f"[{rt.vup}] 动态 MP4 渲染中：{done}/{total} 帧",
                             rt.room_id)

        try:
            self.bus.log("info", f"[{rt.vup}] 开始自动生成动态 MP4：{out.name}",
                         rt.room_id)
            result = await asyncio.to_thread(
                animated_video.render_mp4, html, out, progress=progress)
        except Exception as e:
            self.bus.log("warning",
                         f"[{rt.vup}] 动态 MP4 生成失败："
                         f"{type(e).__name__}: {str(e)[:160]}", rt.room_id)
            return
        self.bus.log("info",
                     f"[{rt.vup}] 动态 MP4 已自动生成：{out}"
                     f"（{result['width']}×{result['height']}，"
                     f"{result['frames']} 帧）", rt.room_id)
        await self._run_report_hook(rt, out, kind="mp4")

    async def _run_report_hook(self, rt: RoomRuntime, artifact,
                               animated: bool = False,
                               kind: str = "html") -> None:
        """战报落盘后执行对应命令；{mp4} 仅用于 MP4，{html}/{png} 用于 HTML。"""
        if kind == "mp4":
            template = self.settings.animated_mp4_hook_cmd.strip()
            if not template:
                return
            cmd = template.replace("{mp4}", str(artifact.resolve()))
        else:
            template = (self.settings.animated_report_hook_cmd if animated
                        else self.settings.report_hook_cmd).strip()
            if not template:
                return
            path = artifact.resolve()
            cmd = template.replace("{html}", str(path)).replace("{png}", str(path))
        self.bus.log("info", f"[{rt.vup}] 战报脚本开始执行：{cmd}", rt.room_id)
        try:
            proc = await asyncio.to_thread(
                subprocess.run, cmd, shell=True, capture_output=True,
                timeout=REPORT_HOOK_TIMEOUT_SEC, **no_window_kwargs())
        except subprocess.TimeoutExpired:
            self.bus.log("warning",
                         f"[{rt.vup}] 战报脚本超时"
                         f"（>{REPORT_HOOK_TIMEOUT_SEC}s），已放弃", rt.room_id)
            return
        except Exception as e:
            self.bus.log("warning",
                         f"[{rt.vup}] 战报脚本启动失败："
                         f"{type(e).__name__}: {str(e)[:120]}", rt.room_id)
            return
        output = (_decode_hook_output(proc.stdout)
                  + _decode_hook_output(proc.stderr)).strip()
        tail = f"：{output[-300:]}" if output else ""
        if proc.returncode == 0:
            self.bus.log("info", f"[{rt.vup}] 战报脚本执行完成{tail}", rt.room_id)
        else:
            self.bus.log("warning",
                         f"[{rt.vup}] 战报脚本执行失败"
                         f"（退出码 {proc.returncode}）{tail}", rt.room_id)

    async def stop_room(self, room_id: int) -> None:
        """取消并等待房间任务退出；任务不存在时静默返回。"""
        task = self.tasks.pop(room_id, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _start_all(self) -> list[int]:
        """错峰启动全部已启用房间，并按配置拉起空闲看门狗；返回实际启动的房间号。"""
        targets = [t for t in self.target_store.targets if t.enabled]
        started: list[int] = []
        for i, t in enumerate(targets):
            if i:
                await asyncio.sleep(START_STAGGER_SEC)
            if not self.is_running(t.room_id):
                await self.start_room(t.room_id)
                started.append(t.room_id)
        if self.settings.idle_stop_minutes > 0:
            if self._idle_task and not self._idle_task.done():
                self._idle_task.cancel()
            self._idle_task = asyncio.create_task(self._idle_watchdog())
        self.bus.emit("state", self.snapshot())
        return started

    async def start_all(self) -> list[int]:
        """对外入口：开始录制全部已启用房间。"""
        self.bus.log("info", "开始录制全部已启用房间")
        return await self._start_all()

    async def stop_all(self) -> None:
        """停止全部房间任务，并关掉空闲看门狗。"""
        if self._idle_task:
            self._idle_task.cancel()
            self._idle_task = None
        ids = list(self.tasks.keys())
        for rid in ids:
            await self.stop_room(rid)
        self.bus.log("info", "全部录制任务已停止")
        self.bus.emit("state", self.snapshot())

    # 设置
    async def apply_settings(self, patch: dict) -> Settings:
        """应用设置补丁；SESSDATA 或存储路径变更时滚动重启运行中的任务。"""
        old_sess = self.settings.effective_sessdata()
        old_records = str(self.settings.records_dir)
        old_weak = str(self.settings.weak_dir)
        old_log = str(self.settings.log_path())
        s = self.settings_store.update(patch)
        self.settings = s
        # 日志目录变更：热切换文件句柄，不影响录制任务
        if str(s.log_path()) != old_log:
            try:
                self.bus.configure_log_file(s.log_path())
                self.bus.log("info", f"日志目录已切换：{s.log_path()}")
            except OSError as e:
                self.bus.log("error", f"日志目录切换失败：{e}")
        path_changed = (str(s.records_dir) != old_records
                        or str(s.weak_dir) != old_weak)
        # SESSDATA 或存储路径变更：滚动重启运行中的房间使其生效
        if s.effective_sessdata() != old_sess or path_changed:
            running = [rid for rid in self.tasks if self.is_running(rid)]
            if running:
                reason = "登录凭证" if s.effective_sessdata() != old_sess else "存储路径"
                self.bus.log("info",
                             f"{reason}已变更，滚动重启 {len(running)} 个录制任务")
                for rid in running:
                    await self.stop_room(rid)
                    await asyncio.sleep(1)
                    await self.start_room(rid)
            if s.effective_sessdata() != old_sess:
                self.login_alert.reset_cycle(self.bus)
        self.bus.emit("state", self.snapshot())
        return s

    # 登录状态巡检与告警
    async def _login_watch_loop(self) -> None:
        """定期检查 SESSDATA 是否有效；失效触发邮件告警，恢复后重置周期。"""
        await asyncio.sleep(LOGIN_CHECK_DELAY)
        while True:
            await self._check_login_once()
            await asyncio.sleep(LOGIN_CHECK_INTERVAL)

    async def _check_login_once(self) -> None:
        """执行一次登录状态检查；网络异常只记日志，不误判为失效。"""
        sessdata = self.settings.effective_sessdata()
        if not sessdata:
            self.login_alert.reset_cycle(self.bus)
            return
        try:
            result = await asyncio.to_thread(verify_sessdata, sessdata)
        except Exception as e:
            self.bus.log("warning",
                         f"检查 B 站登录状态失败：{type(e).__name__}: "
                         f"{str(e)[:80]}")
            return
        if result.get("ok"):
            self.login_alert.reset_cycle(self.bus)
        else:
            reason = str(result.get("message") or "Cookie 未登录或已过期")
            await self.login_alert.report_invalid(reason, self.settings, self.bus)

    def _schedule_login_alert(self, reason: str) -> None:
        """录制协程发现登录失效时调度告警任务，不阻塞重连流程。"""
        task = asyncio.create_task(
            self.login_alert.report_invalid(reason, self.settings, self.bus))
        self._bg_alerts.add(task)
        task.add_done_callback(self._bg_alerts.discard)

    def _schedule_live_mail(self, rt: RoomRuntime, session) -> None:
        """房间开播时按直播间邮件提醒开关调度发送，同一场只发一封。"""
        if not rt.mail_notify:
            return
        key = live_session_key(rt, session)
        if not key or not self.live_mail.claim(rt.room_id, key):
            return
        if not self.settings.mail_enabled or not self.settings.mail_ready():
            self.bus.log(
                "warning",
                f"[{rt.vup}] 开播邮件提醒未发送：请在设置页「邮件通知」启用并补全 SMTP 配置",
                rt.room_id)
            return
        info = {
            "room_id": rt.room_id,
            "vup": rt.vup,
            "anchor_name": rt.anchor_name or rt.vup,
            "title": rt.title,
            "live_start_str": rt.live_start_str or getattr(
                session, "live_start_str", ""),
        }
        task = asyncio.create_task(
            self.live_mail.send_live_start(info, self.settings, self.bus))
        self._bg_alerts.add(task)
        task.add_done_callback(self._bg_alerts.discard)

    # 空闲看门狗
    async def _idle_watchdog(self) -> None:
        """全部房间关播满 idle_stop_minutes 分钟就自动停录；查询失败保守视为在播，不误停。"""
        minutes = max(1, self.settings.idle_stop_minutes)
        self.bus.log("info",
                     f"空闲停止已启用：全部房间关播 {minutes} 分钟后自动停止")
        offline_since: float | None = None
        async with httpx.AsyncClient(headers=P.HEADERS, timeout=10) as http:
            while True:
                await asyncio.sleep(WATCHDOG_POLL_SEC)
                any_live = False
                for t in self.target_store.targets:
                    try:
                        d = (await http.get(
                            "https://api.live.bilibili.com/room/v1/Room/get_info",
                            params={"room_id": t.room_id})).json().get("data", {})
                        if d.get("live_status") == 1:
                            any_live = True
                            break
                    except Exception:
                        any_live = True  # 查询失败：不误停
                        break
                if any_live:
                    if offline_since is not None:
                        self.bus.log("info", "检测到房间开播，关播计时已重置")
                    offline_since = None
                    continue
                now = time.time()
                if offline_since is None:
                    offline_since = now
                    self.bus.log("info",
                                 f"全部房间已关播，{minutes} 分钟后自动停止")
                elif now - offline_since >= minutes * 60:
                    self.bus.log("warning",
                                 f"全部房间关播已满 {minutes} 分钟，自动停止录制")
                    await self.stop_all()
                    return

    def idle_reasons(self) -> list[str]:
        """汇总影响重启的录制与后期任务；查询异常时保守返回忙碌。"""
        reasons: list[str] = []
        try:
            for rt in self.runtimes.values():
                if rt.live_status == 1 and self.is_running(rt.room_id):
                    reasons.append("直播间正在直播或等待下播收尾")
                    break
                if rt.current_file:
                    reasons.append("弹幕记录文件尚未关闭")
                    break
                if rt.video_active:
                    reasons.append("视频直录尚未结束")
                    break
            pending_reports = [t for t in self._bg_reports if not t.done()]
            pending_stagger = [t for t in self._bg_stagger if not t.done()]
            if pending_reports:
                reasons.append("自动战报或产物脚本尚未完成")
            if pending_stagger:
                reasons.append("房间正在错峰启动录制")
            if self._last_live_end and time.monotonic() - self._last_live_end < 90:
                reasons.append("刚下播，正在等待战报和切片任务启动")
            from .video_recorder import active_clip_count
            if active_clip_count():
                reasons.append("自动切片或字幕收尾尚未完成")
        except Exception as e:
            self.bus.log("warning", f"检查录制活动状态失败，暂缓自动升级：{e}")
            reasons.append("无法确认录制任务是否结束")
        return list(dict.fromkeys(reasons))

    # 状态聚合
    def snapshot(self) -> dict:
        """聚合全部房间状态与全局统计，供前端定时快照和按需查询。"""
        rooms = [self.runtimes[t.room_id].snapshot()
                 if t.room_id in self.runtimes else
                 self._make_rt(t).snapshot()
                 for t in self.target_store.targets]
        totals = {"danmaku": 0, "super_chat": 0, "gift": 0, "guard": 0,
                  "emoticon_skipped": 0, "moderation": 0}
        running = connected = live = 0
        video_active = video_armed = 0
        rate = 0
        for r in rooms:
            if r["running"]:
                running += 1
            if r["connected"]:
                connected += 1
            if r["live_status"] == 1 and r["running"]:
                live += 1
            # 视频录制独立计数：active=视频流正在落盘；armed=任务运行中且该房间已勾选视频
            if r.get("video_active"):
                video_active += 1
            if r["running"] and r.get("record_video"):
                video_armed += 1
            rate += r["rate_per_min"]
            for k in totals:
                totals[k] += r["counters"].get(k, 0)
        return {
            "version": __version__,
            "server_time": time.time(),
            "uptime": int(time.time() - self.started_at) if self.started_at else 0,
            "recording": running > 0,
            "running_count": running,
            "connected_count": connected,
            "live_count": live,
            "video_active_count": video_active,
            "video_armed_count": video_armed,
            "rate_per_min": rate,
            "totals": totals,
            "settings": self.settings.public_dict(),
            "rooms": rooms,
        }
