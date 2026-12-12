"""空闲自动升级协调器。

轮询只读取状态，不做高频网络请求。发现新版本后先下载校验，等录制与后期任务
连续空闲，再进入维护闭锁和最终替换。下载可以在忙碌时完成，退出前的守卫不可省略。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from recorder import activity, updater

POLL_SEC = 30.0
IDLE_STABLE_SEC = 60.0
FAILURE_RETRY_SEC = 30 * 60.0


class IdleUpdateCoordinator:
    """按最新设置决定是否自动下载 / 应用更新；手动升级不经过这里。"""

    def __init__(self, settings_provider: Callable, idle_reasons: Callable[[], list[str]],
                 shutdown, restart=None, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], object] = asyncio.sleep) -> None:
        self._settings_provider = settings_provider
        self._idle_reasons = idle_reasons
        self._shutdown = shutdown
        self._restart = restart
        self._clock = clock
        self._sleep = sleep
        self._task: asyncio.Task | None = None
        self._idle_since: float | None = None
        self._phase = "watching"
        self._detail = ""
        self._retry_at = 0.0
        self._failed_version = ""
        self._enabled_seen = False
        self._last_version = ""
        self._owner = f"auto:{id(self)}"

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="idle-update")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        activity.leave_maintenance(self._owner)

    def _enabled(self) -> bool:
        try:
            return bool(self._settings_provider().auto_update_idle)
        except Exception:
            return False

    def _reset_idle(self) -> None:
        self._idle_since = None

    def _current_reasons(self) -> list[str]:
        reasons = list(activity.active_reasons())
        try:
            reasons.extend(self._idle_reasons() or [])
        except Exception:
            reasons.append("无法确认录制任务是否结束")
        return list(dict.fromkeys(str(r) for r in reasons if r))

    def _public_snapshot(self) -> dict:
        enabled = self._enabled()
        reasons = self._current_reasons()
        now = self._clock()
        if self._idle_since is None:
            idle_seconds = 0.0
        else:
            idle_seconds = max(0.0, now - self._idle_since)
        supported = updater.auto_supported()
        if not enabled:
            phase, detail = "disabled", "已关闭，仅手动升级"
        elif not supported:
            phase, detail = "unsupported", updater.capability_reason()
        elif self._phase == "failed" and now < self._retry_at:
            phase, detail = "failed", self._detail or "上次自动升级失败"
        elif reasons:
            phase = "waiting" if self._phase not in ("downloading", "applying") else self._phase
            detail = "；".join(reasons[:3])
        else:
            detail = self._detail
            phase = self._phase
        if phase in ("watching", "waiting") and not reasons:
            detail = f"连续空闲 {int(idle_seconds)} 秒后自动升级"
        return {
            "enabled": enabled,
            "supported": supported,
            "idle": not reasons,
            "reasons": reasons,
            "idle_seconds": idle_seconds,
            "required_idle_seconds": IDLE_STABLE_SEC,
            "phase": phase,
            "detail": detail,
            "retry_at": (time.time() + max(0.0, self._retry_at - now)
                         if self._retry_at > now else None),
            "maintenance": activity.maintenance(),
        }

    def snapshot(self) -> dict:
        """返回状态副本；空闲计时只在轮询时推进，界面不自行推测任务。"""
        return self._public_snapshot()

    def _failure(self, version: str, message: str) -> None:
        self._phase = "failed"
        self._detail = message
        self._failed_version = version
        self._retry_at = self._clock() + FAILURE_RETRY_SEC
        self._reset_idle()

    def _guard(self) -> bool:
        """最终切换前的守卫；通过时持有维护锁，失败立即解除。"""
        if self._current_reasons():
            self._reset_idle()
            activity.leave_maintenance(self._owner)
            return False
        if not activity.enter_maintenance(self._owner):
            return False
        # 进入闭锁后再查一次，和 try_begin 共用同一把锁，挡住竞态中的新任务。
        if self._current_reasons():
            activity.leave_maintenance(self._owner)
            self._reset_idle()
            return False
        return True

    def release(self) -> None:
        """升级未进入退出阶段时解除维护闭锁。"""
        activity.leave_maintenance(self._owner)

    async def tick(self) -> None:
        """执行一轮状态判断；网络与解压由 updater 的后台线程负责。"""
        if not self._enabled():
            self._phase = "disabled"
            self._enabled_seen = False
            self._reset_idle()
            activity.leave_maintenance(self._owner)
            return
        if not self._enabled_seen:
            self._enabled_seen = True
            self._retry_at = 0.0
            self._failed_version = ""
        if not updater.auto_supported() or self._shutdown is None:
            self._phase = "unsupported"
            return
        status = updater.status()
        latest = status.get("latest") or {}
        version = str(latest.get("version") or "")
        if version != self._last_version:
            self._last_version = version
            self._failed_version = ""
            self._retry_at = 0.0
        if not status.get("has_update"):
            self._phase = "watching"
            self._detail = "当前已是最新版本"
            self._retry_at = 0.0
            self._reset_idle()
            return
        if self._phase == "failed" and self._clock() < self._retry_at:
            return
        if self._phase == "failed" and self._clock() >= self._retry_at:
            self._phase = "watching"
            self._failed_version = ""
        job = updater.get_job()
        state = job.get("state")
        if state in ("downloading", "verifying", "extracting", "applying"):
            self._phase = state
            self._detail = str(job.get("message") or "")
            return
        if state == "prepared":
            self._phase = state
            self._detail = str(job.get("message") or "正在准备升级")
            return
        if state == "error":
            self._failure(version, str(job.get("error") or "自动升级失败"))
            # 清除一次性错误状态，退避结束后才允许重新下载。
            updater._set_job(state="idle", progress=0, error="", message="")
            return
        reasons = self._current_reasons()
        now = self._clock()
        if reasons:
            self._reset_idle()
            if state == "ready":
                self._phase = "ready"
                self._detail = "升级包已就绪，等待录制和后台任务结束"
            else:
                self._phase = "waiting"
                self._detail = "；".join(reasons[:3])
            return
        if self._idle_since is None:
            self._idle_since = now
        if now - self._idle_since < IDLE_STABLE_SEC:
            self._phase = "waiting"
            return
        if state in ("idle", "error"):
            try:
                updater.start_download()
                self._phase = "downloading"
                self._detail = "正在下载升级包"
            except updater.UpdateError as e:
                self._failure(version, str(e))
            return
        if state == "ready":
            if job.get("error"):
                self._failure(version, str(job.get("error")))
                return
            try:
                updater.apply_update(
                    self._shutdown, idle_guard=self._guard,
                    restart=self._restart, release_guard=self.release)
                self._phase = "applying"
                self._detail = "正在准备升级并做最后空闲检查"
            except updater.UpdateError as e:
                self.release()
                self._failure(version, str(e))
            return
        if state == "prepared":
            # 上一次最终守卫失败后，后台任务已回到 ready；这里仅作兜底。
            self._phase = "ready"

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._detail = f"自动升级检查异常：{type(e).__name__}"
            await self._sleep(POLL_SEC)
