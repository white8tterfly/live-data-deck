"""空闲自动升级状态机与活动登记测试。"""
from __future__ import annotations

import asyncio
import functools
import time

import pytest

from recorder import activity, auto_update, updater


def async_test(func):
    """用标准库运行异步用例，避免为少量状态机测试增加 pytest-asyncio。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        return asyncio.run(func(*args, **kwargs))
    return wrapper


@pytest.fixture(autouse=True)
def _clean_activity():
    activity.reset()
    yield
    activity.reset()


class _Settings:
    auto_update_idle = True


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _coordinator(monkeypatch, reasons=None):
    clock = _Clock()
    reasons = [] if reasons is None else reasons
    stopped = []
    coord = auto_update.IdleUpdateCoordinator(
        lambda: _Settings(), lambda: list(reasons),
        lambda: stopped.append(True), clock=clock)
    monkeypatch.setattr(updater, "auto_supported", lambda: True)
    monkeypatch.setattr(updater, "status", lambda: {
        "has_update": True,
        "latest": {"version": "9.9.9"},
    })
    return coord, clock, reasons, stopped


def test_sensitive_request_only_protects_new_work():
    """只读查询、设置保存、停止和更新接口不进入维护闭锁。"""
    assert activity.sensitive_request("POST", "/api/rooms/12/start") == "record"
    assert activity.sensitive_request("POST", "/api/report/image") == "export"
    assert activity.sensitive_request("POST", "/api/videos/cut") == "clip"
    assert activity.sensitive_request("GET", "/api/rooms/12/start") == ""
    assert activity.sensitive_request("PUT", "/api/settings") == ""
    assert activity.sensitive_request("POST", "/api/rooms/12/stop") == ""
    assert activity.sensitive_request("POST", "/api/update/apply") == ""


def test_maintenance_atomically_rejects_new_task():
    """维护锁和活动计数使用同一把锁，拒绝后不会留下计数。"""
    assert activity.try_begin("record") is True
    activity.end("record")
    activity.enter_maintenance()
    assert activity.try_begin("record") is False
    assert activity.snapshot() == {}
    activity.leave_maintenance()
    assert activity.try_begin("record") is True
    activity.end("record")


def test_disabled_does_not_download(monkeypatch):
    """默认关闭时即使有新版本也不调用下载。"""
    clock = _Clock()
    stopped = []

    class Off:
        auto_update_idle = False

    coord = auto_update.IdleUpdateCoordinator(
        lambda: Off(), lambda: [], lambda: stopped.append(1), clock=clock)

    def boom():
        raise AssertionError("不应下载")

    monkeypatch.setattr(updater, "start_download", boom)
    asyncio.run(coord.tick())
    assert coord.snapshot()["phase"] == "disabled"
    assert stopped == []


@async_test
async def test_offline_polling_is_idle_but_stability_window_waits(monkeypatch):
    """无忙因的前 60 秒只等待，连续满足后才自动下载。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)
    calls = []
    monkeypatch.setattr(updater, "get_job", lambda: {"state": "idle"})
    monkeypatch.setattr(updater, "start_download",
                        lambda: calls.append(1) or {"state": "downloading"})

    await coord.tick()
    assert calls == []
    clock.now += 59
    await coord.tick()
    assert calls == []
    clock.now += 2
    await coord.tick()
    assert calls == [1]
    assert stopped == []


@async_test
async def test_busy_resets_idle_timer(monkeypatch):
    """录制出现后重新计时，忙碌时不下载。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)
    calls = []
    monkeypatch.setattr(updater, "get_job", lambda: {"state": "idle"})
    monkeypatch.setattr(updater, "start_download", lambda: calls.append(1))

    await coord.tick()
    clock.now += 30
    reasons.append("视频直录尚未结束")
    await coord.tick()
    clock.now += 100
    await coord.tick()
    assert calls == []
    reasons.clear()
    await coord.tick()
    clock.now += 61
    await coord.tick()
    assert calls == [1]


@async_test
async def test_ready_applies_only_after_stable_idle(monkeypatch):
    """已就绪的包仍需经过 60 秒空闲与最终守卫才调用 apply。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)
    applied = []
    monkeypatch.setattr(updater, "get_job", lambda: {"state": "ready"})

    def fake_apply(shutdown, idle_guard=None, restart=None, **kwargs):
        applied.append(idle_guard())
        return {"state": "applying"}

    monkeypatch.setattr(updater, "apply_update", fake_apply)
    await coord.tick()
    clock.now += 61
    await coord.tick()
    assert applied == [True]
    assert activity.maintenance() is True
    coord.release()


def test_final_guard_failure_releases_maintenance(monkeypatch):
    """最终复查发现忙因时不持有闭锁，下一次可重新尝试。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)
    assert coord._guard() is True
    assert activity.maintenance() is True
    reasons.append("弹幕记录文件尚未关闭")
    assert coord._guard() is False
    assert activity.maintenance() is False


def test_disabling_auto_does_not_release_manual_lock(monkeypatch):
    """关闭自动升级只能释放自己的锁，不能放开手动升级的最后切换。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)
    assert activity.enter_maintenance("manual") is True
    coord.release()
    assert activity.maintenance() is True
    assert activity.try_begin("record") is False
    activity.leave_maintenance("manual")
    assert activity.try_begin("record") is True
    activity.end("record")


@async_test
async def test_error_backoff_and_new_version_reset(monkeypatch):
    """失败后 30 分钟内不反复下载，新版本可重置退避。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)
    latest = {"version": "9.9.9"}
    monkeypatch.setattr(updater, "status", lambda: {
        "has_update": True, "latest": latest})
    job = {"state": "error", "error": "网络失败"}
    monkeypatch.setattr(updater, "get_job", lambda: dict(job))
    monkeypatch.setattr(updater, "_set_job", lambda **kw: job.update(kw))
    await coord.tick()
    retry = coord.snapshot()["retry_at"]
    assert retry is not None and retry > time.time()
    assert retry <= time.time() + auto_update.FAILURE_RETRY_SEC + 2
    job["state"] = "idle"
    calls = []
    monkeypatch.setattr(updater, "start_download", lambda: calls.append(1))
    clock.now += 60
    await coord.tick()
    assert calls == []
    latest["version"] = "10.0.0"
    await coord.tick()
    assert coord.snapshot()["retry_at"] is None


@async_test
async def test_unknown_activity_query_blocks(monkeypatch):
    """忙因查询异常时保守等待，绝不在无法确认时空闲升级。"""
    coord, clock, reasons, stopped = _coordinator(monkeypatch)

    def boom():
        raise RuntimeError("state unavailable")

    coord._idle_reasons = boom
    assert "无法确认录制任务是否结束" in coord.snapshot()["reasons"]
    assert coord._guard() is False
    assert activity.maintenance() is False
