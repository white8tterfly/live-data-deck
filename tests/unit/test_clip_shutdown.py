"""自动切片设置传递与关闭收尾的 manager 层回归。"""
import asyncio

import pytest

from recorder import manager as manager_mod
from recorder import video_recorder as vr_mod
from recorder.manager import RecorderManager


@pytest.mark.tc("TC-CSLR-I05")
def test_shutdown_drains_auto_clips(manager, monkeypatch):
    """shutdown 在 stop_all 后等待切片，再关闭事件总线。"""
    order = []

    async def fake_stop_all():
        order.append("stop_all")

    async def fake_drain(bus, timeout=vr_mod.AUTO_CLIP_DRAIN_TIMEOUT_SEC):
        order.append(("drain", bus is manager.bus, timeout))
        return True

    async def fake_snapshot_loop():
        await asyncio.sleep(3600)

    monkeypatch.setattr(manager, "stop_all", fake_stop_all)
    monkeypatch.setattr(vr_mod, "drain_auto_clips", fake_drain)

    async def scenario():
        manager._snapshot_task = asyncio.create_task(fake_snapshot_loop())
        await manager.shutdown()

    asyncio.run(scenario())
    assert order[0] == "stop_all"
    assert order[1][0] == "drain"
    assert order[1][1] is True
    assert manager._snapshot_task.cancelled()


@pytest.mark.tc("TC-CSLR-I01", "TC-CSLR-I02")
def test_start_room_passes_live_settings_provider(manager, monkeypatch):
    """启动房间时把 manager.settings 的实时提供者传入录制协程。"""
    captured = {}

    async def fake_record_room(rt, snap, bus, **kwargs):
        captured.update(kwargs)
        await asyncio.sleep(3600)

    manager.runtimes[1] = manager._make_rt(
        manager.target_store.add(1, "主播甲", enabled=False))
    monkeypatch.setattr(manager_mod, "record_room", fake_record_room)

    async def scenario():
        manager.is_running = lambda _room_id: False
        await RecorderManager.start_room(manager, 1)
        await asyncio.sleep(0)
        provider = captured["settings_provider"]
        assert provider() is manager.settings
        manager.settings.clip_auto_clean = True
        assert provider().clip_auto_clean is True
        task = manager.tasks[1]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
