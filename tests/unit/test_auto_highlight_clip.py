"""下播自动切片：配置三处同步、目录派生、高能窗口产物与降级。

不装 ffmpeg、不连 B 站：高能检测与 ffmpeg 调用都替换成替身，
只验证「配置可持久化 → 下播拿到场次信息 → 按窗口写出两个版本」这条链路。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from recorder import highlights as highlights_mod
from recorder import media as media_mod
from recorder import video_recorder as vr_mod
from recorder.config import Settings, SettingsStore
from recorder.events import EventBus
from recorder.models import RoomRuntime

BASE = "live_20260101_1200"


def _prepare_session(tmp_path, settings: Settings) -> tuple[dict, str]:
    """在视频目录造一场最小场次：meta + FLV 分段 + ASS + 弹幕 jsonl。"""
    vup = "主播甲"
    out_dir = settings.video_path() / vup
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{BASE}.flv").write_bytes(b"FLV\x01fake")
    (out_dir / f"{BASE}.ass").write_text("[Events]\n", encoding="utf-8")
    meta = {
        "_type": "video_session", "base": BASE,
        "start_ts": 1735660800.0, "end_ts": 1735664400.0,
        "jsonl": f"{BASE}.jsonl", "ass": f"{BASE}.ass",
        "segments": [{"file": f"{BASE}.flv", "start_ts": 1735660800.0,
                      "end_ts": 1735664400.0, "discarded": False}],
    }
    meta_path = vr_mod.meta_path_for(out_dir, BASE)
    vr_mod.write_meta(meta, meta_path)
    rec_dir = settings.records_dir / vup
    rec_dir.mkdir(parents=True, exist_ok=True)
    (rec_dir / f"{BASE}.jsonl").write_text(
        json.dumps({"_type": "danmaku", "text": "hi", "ts": 1735660800.0}) + "\n",
        encoding="utf-8")
    ended = {"reason": "live_end", "base": BASE, "jsonl": f"{BASE}.jsonl"}
    return ended, vup


def test_clip_settings_defaults(isolated_paths):
    """两个开关默认关闭；目录留空时分别落到视频目录下 clips/clean 与 clips/danmaku。"""
    s = Settings()
    assert s.clip_auto_clean is False
    assert s.clip_auto_danmaku is False
    assert s.clip_dir_clean == ""
    assert s.clip_dir_danmaku == ""
    assert s.clip_clean_root() == s.video_path() / "clips" / "clean"
    assert s.clip_danmaku_root() == s.video_path() / "clips" / "danmaku"


def test_clip_settings_roundtrip(isolated_paths, tmp_path):
    """开关与自定义目录可保存并重新加载；公开配置带生效路径。"""
    clean = tmp_path / "clips_clean"
    danmaku = tmp_path / "clips_danmaku"
    store = SettingsStore()
    saved = store.update({
        "clip_auto_clean": True,
        "clip_auto_danmaku": True,
        "clip_dir_clean": f'  "{clean}"  ',
        "clip_dir_danmaku": f'  "{danmaku}"  ',
    })
    assert saved.clip_auto_clean is True
    assert saved.clip_auto_danmaku is True
    assert saved.clip_dir_clean == str(clean)
    assert saved.clip_dir_danmaku == str(danmaku)

    reloaded = SettingsStore()
    assert reloaded.settings.clip_auto_clean is True
    public = reloaded.settings.public_dict()
    assert public["clip_auto_clean"] is True
    assert public["clip_auto_danmaku"] is True
    assert public["clip_clean_dir_effective"] == str(clean)
    assert public["clip_danmaku_dir_effective"] == str(danmaku)


def test_clip_dir_rejects_file_path(isolated_paths):
    """切片目录指向一个已存在的文件时，保存应被拒绝。"""
    bad = isolated_paths["config_dir"] / "not_a_dir.txt"
    bad.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        SettingsStore().update({"clip_dir_clean": str(bad)})


def test_part_start_ts_reads_kept_segment():
    """分段起点按未丢弃记录取值；缺失返回 None。"""
    meta = {"segments": [
        {"file": "a.flv", "start_ts": 100.0, "discarded": False},
        {"file": "b.flv", "start_ts": 200.0, "discarded": True},
    ]}
    assert vr_mod._part_start_ts(meta, "a.flv") == 100.0
    assert vr_mod._part_start_ts(meta, "b.flv") is None
    assert vr_mod._part_start_ts(meta, "c.flv") is None


def test_schedule_auto_clip_skips_when_both_off(monkeypatch):
    """两个开关都关闭时不创建后台任务。"""
    rt = RoomRuntime(room_id=1, vup="主播甲")
    settings = Settings()
    bus = EventBus()

    async def _run():
        before = len(vr_mod._bg_clips)
        vr_mod._schedule_auto_clip(rt, settings, bus, {})
        assert len(vr_mod._bg_clips) == before

    asyncio.run(_run())


@pytest.mark.parametrize("latest_on", [True, False])
def test_video_supervise_uses_latest_clip_settings_on_live_end(
        monkeypatch, latest_on):
    """下播调度按 provider 的最新开关执行，而不是录制启动时的相反快照。"""
    import types

    rt = RoomRuntime(room_id=1, vup="主播甲")
    rt.record_video = True
    snapshot = Settings()
    snapshot.clip_auto_clean = not latest_on
    latest = Settings()
    latest.clip_auto_clean = latest_on
    latest.clip_dir_clean = "D:/new-clean"
    bus = EventBus()
    seen = []
    session = types.SimpleNamespace(
        title="测试", live_status=1, refresh_info=lambda: None)

    async def fake_run_one(*_args):
        await asyncio.sleep(0.01)
        session.live_status = 0
        return {"reason": "live_end", "base": BASE, "jsonl": f"{BASE}.jsonl"}

    async def fake_analyze(*_args):
        return None

    async def fake_clip(_rt, s, _bus, ended):
        seen.append((s, ended))

    monkeypatch.setattr(vr_mod, "_run_one_session", fake_run_one)
    monkeypatch.setattr(vr_mod, "_auto_analyze_session", fake_analyze)
    monkeypatch.setattr(vr_mod, "_auto_clip_session", fake_clip)

    async def scenario():
        vr_mod._bg_clips.clear()
        task = asyncio.create_task(vr_mod.video_supervise(
            rt, session, snapshot, bus, global_on=lambda: True,
            title_keywords=lambda: "", settings_provider=lambda: latest))
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.01)
        if not latest_on:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await vr_mod.drain_auto_clips(timeout=1)

    asyncio.run(scenario())
    if latest_on:
        assert seen and seen[0][0] is latest
        assert seen[0][0].clip_dir_clean == "D:/new-clean"
    else:
        assert seen == []


def test_video_supervise_snapshot_without_provider(monkeypatch):
    """未传 provider 时继续使用启动快照，保持 CLI 与旧调用兼容。"""
    import types

    rt = RoomRuntime(room_id=1, vup="主播甲")
    rt.record_video = True
    snapshot = Settings()
    snapshot.clip_auto_clean = True
    bus = EventBus()
    seen = []
    session = types.SimpleNamespace(
        title="测试", live_status=1, refresh_info=lambda: None)

    async def fake_run_one(*_args):
        await asyncio.sleep(0.01)
        session.live_status = 0
        return {"reason": "live_end", "base": BASE}

    async def fake_clip(_rt, s, _bus, ended):
        seen.append(s)

    monkeypatch.setattr(vr_mod, "_run_one_session", fake_run_one)
    monkeypatch.setattr(vr_mod, "_auto_clip_session", fake_clip)

    async def scenario():
        task = asyncio.create_task(vr_mod.video_supervise(
            rt, session, snapshot, bus, global_on=lambda: True,
            title_keywords=lambda: ""))
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert seen == [snapshot]


def test_drain_auto_clips_empty_set():
    """没有后台切片时立即返回成功。"""
    async def scenario():
        vr_mod._bg_clips.clear()
        assert await vr_mod.drain_auto_clips(timeout=0.01) is True

    asyncio.run(scenario())


def test_drain_auto_clips_waits_and_consumes_exception():
    """正常任务会被等待；异常任务不会在关闭时重复抛出。"""
    async def scenario():
        vr_mod._bg_clips.clear()
        finished = []

        async def ok_job():
            await asyncio.sleep(0.01)
            finished.append(True)

        async def bad_job():
            raise RuntimeError("clip failed")

        tasks = [asyncio.create_task(ok_job()),
                 asyncio.create_task(bad_job())]
        vr_mod._bg_clips.update(tasks)
        assert await vr_mod.drain_auto_clips(timeout=1) is True
        assert finished == [True]
        vr_mod._bg_clips.clear()

    asyncio.run(scenario())


def test_drain_auto_clips_timeout_logs_warning():
    """超时返回 False 并写 warning，不抛 TimeoutError，也不取消任务。"""
    async def scenario():
        vr_mod._bg_clips.clear()
        bus = EventBus()
        task = asyncio.create_task(asyncio.sleep(10))
        vr_mod._bg_clips.add(task)
        assert await vr_mod.drain_auto_clips(bus, timeout=0.01) is False
        assert any("仍有 1 个自动切片任务" in rec["msg"]
                   for rec in bus.log_buffer)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        vr_mod._bg_clips.clear()

    asyncio.run(scenario())


def test_auto_clip_outputs_both_versions(tmp_path, monkeypatch):
    """开关开启时按窗口产出无弹幕 FLV 与弹幕烧录 MP4，命名含场次与窗口序号。"""
    settings = Settings()
    ended, vup = _prepare_session(tmp_path, settings)
    settings.clip_auto_clean = True
    settings.clip_auto_danmaku = True
    settings.clip_dir_clean = str(tmp_path / "out_clean")
    settings.clip_dir_danmaku = str(tmp_path / "out_danmaku")

    monkeypatch.setattr(media_mod, "find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(highlights_mod, "detect_highlights",
                        lambda *a, **k: {"windows": [{
                            "start_ts": 1735660900.0,
                            "seek": {"part": f"{BASE}.flv",
                                     "start_sec": 100.0, "end_sec": 160.0},
                        }]})

    def fake_cut(src, dst, start, duration):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"clip")
        return {"file": dst.name, "size": 4, "cmd": ""}

    def fake_shift(src, dst, offset):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("shifted", encoding="utf-8")

    def fake_burn(ff, src, ass, dst, *args):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"mp4")
        return {"file": dst.name, "size": 3}

    monkeypatch.setattr(media_mod, "cut_clip", fake_cut)
    monkeypatch.setattr(media_mod, "shift_ass", fake_shift)
    monkeypatch.setattr(media_mod, "burn_subtitle", fake_burn)

    bus = EventBus()
    rt = RoomRuntime(room_id=1, vup=vup)
    asyncio.run(vr_mod._auto_clip_session(rt, settings, bus, ended))

    clean_files = list((tmp_path / "out_clean" / vup).glob(f"{BASE}.clip_01_*.flv"))
    danmaku_files = list(
        (tmp_path / "out_danmaku" / vup).glob(f"{BASE}.clip_01_*.danmaku.mp4"))
    assert len(clean_files) == 1
    assert len(danmaku_files) == 1
    assert any("自动切片完成" in rec["msg"] for rec in bus.log_buffer)


@pytest.mark.tc("TC-CLIPEP-B02")
def test_auto_clip_uses_cross_point_position_fix(tmp_path, monkeypatch):
    """自动弹幕切片走真实 shift_ass，切点前已入场的弹幕不会从右侧重启。"""
    settings = Settings()
    ended, vup = _prepare_session(tmp_path, settings)
    settings.clip_auto_danmaku = True
    settings.clip_dir_danmaku = str(tmp_path / "out_danmaku")
    out_dir = settings.video_path() / vup
    ass_path = out_dir / f"{BASE}.ass"
    ass_path.write_text(
        "[Script Info]\n"
        "Dialogue: 0,0:01:38.00,0:01:47.00,Danmaku,,0,0,0,,"
        r"{\an7\move(1920,100,-100,100)}跨点弹幕" + "\n",
        encoding="utf-8")

    monkeypatch.setattr(media_mod, "find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(highlights_mod, "detect_highlights",
                        lambda *a, **k: {"windows": [{
                            "start_ts": 1735660900.0,
                            "seek": {"part": f"{BASE}.flv",
                                     "start_sec": 100.0, "end_sec": 160.0},
                        }]})
    captured = {}

    def fake_burn(ff, src, ass, dst, *args):
        captured["ass"] = ass.read_text(encoding="utf-8")
        captured["start"] = args[3] if len(args) > 3 else None
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"mp4")
        return {"file": dst.name, "size": 3}

    monkeypatch.setattr(media_mod, "burn_subtitle", fake_burn)
    bus = EventBus()
    rt = RoomRuntime(room_id=1, vup=vup)
    asyncio.run(vr_mod._auto_clip_session(rt, settings, bus, ended))

    assert r"\move(1471.1,100.0,-100,100)" in captured["ass"]
    assert "0:00:00.00,0:00:07.00" in captured["ass"]
    assert not list((tmp_path / "out_danmaku").rglob("*.ass"))


def test_auto_clip_only_clean_when_danmaku_off(tmp_path, monkeypatch):
    """只开无弹幕版时不产出 MP4。"""
    settings = Settings()
    ended, vup = _prepare_session(tmp_path, settings)
    settings.clip_auto_clean = True
    settings.clip_auto_danmaku = False
    settings.clip_dir_clean = str(tmp_path / "out_clean")

    monkeypatch.setattr(media_mod, "find_ffmpeg",
                        lambda: {"path": "ffmpeg", "version": "test"})
    monkeypatch.setattr(highlights_mod, "detect_highlights",
                        lambda *a, **k: {"windows": [{
                            "start_ts": 1735660900.0,
                            "seek": {"part": f"{BASE}.flv",
                                     "start_sec": 100.0, "end_sec": 160.0},
                        }]})
    def fake_cut(src, dst, start, duration):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"clip")
        return {"file": dst.name, "size": 4}

    monkeypatch.setattr(media_mod, "cut_clip", fake_cut)

    def _no_burn(*a, **k):
        raise AssertionError("弹幕版关闭时不应调用烧录")

    monkeypatch.setattr(media_mod, "burn_subtitle", _no_burn)

    bus = EventBus()
    rt = RoomRuntime(room_id=1, vup=vup)
    asyncio.run(vr_mod._auto_clip_session(rt, settings, bus, ended))

    assert list((tmp_path / "out_clean" / vup).glob("*.flv"))
    assert not list((tmp_path / "out_danmaku").rglob("*.mp4"))


def test_auto_clip_without_ffmpeg_only_logs(tmp_path, monkeypatch):
    """ffmpeg 缺失时只记 warning，不创建任何产物。"""
    settings = Settings()
    ended, vup = _prepare_session(tmp_path, settings)
    settings.clip_auto_clean = True
    settings.clip_dir_clean = str(tmp_path / "out_clean")

    monkeypatch.setattr(media_mod, "find_ffmpeg", lambda: None)

    bus = EventBus()
    rt = RoomRuntime(room_id=1, vup=vup)
    asyncio.run(vr_mod._auto_clip_session(rt, settings, bus, ended))

    assert not (tmp_path / "out_clean").exists()
    assert any("未检测到 ffmpeg" in rec["msg"] for rec in bus.log_buffer)


def test_auto_clip_missing_jsonl_only_logs(tmp_path, monkeypatch):
    """弹幕记录缺失时只记 warning，不调用 ffmpeg。"""
    settings = Settings()
    ended, vup = _prepare_session(tmp_path, settings)
    settings.clip_auto_clean = True
    settings.records_dir.joinpath(vup, f"{BASE}.jsonl").unlink()

    bus = EventBus()
    rt = RoomRuntime(room_id=1, vup=vup)
    asyncio.run(vr_mod._auto_clip_session(rt, settings, bus, ended))

    assert any("弹幕记录缺失" in rec["msg"] for rec in bus.log_buffer)
