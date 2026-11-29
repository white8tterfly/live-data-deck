"""直播结束自动生成战报：配置三处同步、目录派生、后台生成与降级。

不起录制协程、不出网：战报在线补全被替换成恒等函数，只验证
「配置可持久化 → 下播回调拿到文件名 → 线程内渲染落盘」这条链路。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from recorder import manager as manager_mod
from recorder import report as report_mod
from recorder import room_task as room_task_mod
from recorder.config import Settings, SettingsStore
from recorder.events import EventBus
from recorder.models import RoomRuntime


def _write_session(path) -> None:
    """写一份最小可解析的录制文件（场次头 + 两条弹幕 + 一条 SC）。"""
    rows = [
        {"_type": "session_header", "room_id": 1, "vup": "主播甲",
         "anchor_name": "主播甲", "title": "自动战报测试场", "live_status": 1,
         "collected_at": "2026-01-01T00:00:00+00:00"},
        {"_type": "danmaku", "text": "第一条", "uid_anon": "0123456789abcdef",
         "uname_anon": "观众A", "ts": 1735660800.0},
        {"_type": "danmaku", "text": "第二条", "uid_anon": "fedcba9876543210",
         "uname_anon": "观众B", "ts": 1735660860.0},
        {"_type": "super_chat", "text": "支持", "uid_anon": "0123456789abcdef",
         "uname_anon": "观众A", "price_rmb": 30, "ts": 1735660900.0},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def test_report_settings_defaults(isolated_paths):
    """新字段默认关闭；战报目录留空时落到 数据目录/reports。"""
    s = Settings()
    assert s.auto_report is False
    assert s.report_dir == ""
    assert s.report_path() == isolated_paths["data_dir"] / "reports"


def test_report_settings_roundtrip(isolated_paths):
    """开关与自定义目录可保存并重新加载；公开配置带生效路径。"""
    out = isolated_paths["config_dir"] / "my_reports"
    store = SettingsStore()
    saved = store.update({"auto_report": True,
                          "report_dir": f'  "{out}"  '})
    assert saved.auto_report is True
    assert saved.report_dir == str(out)

    reloaded = SettingsStore()
    assert reloaded.settings.auto_report is True
    assert reloaded.settings.report_dir == str(out)
    public = reloaded.settings.public_dict()
    assert public["auto_report"] is True
    assert public["report_dir_effective"] == str(out)


def test_report_dir_rejects_file_path(isolated_paths):
    """战报目录指向一个已存在的文件时，保存应被拒绝。"""
    bad = isolated_paths["config_dir"] / "not_a_dir.txt"
    bad.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        SettingsStore().update({"report_dir": str(bad)})


def test_safe_filename_part():
    """主播名里的 Windows 非法字符被替换，纯点 / 空白得到空串供回退。"""
    assert manager_mod._safe_filename_part('a/b:c*?"<>|') == "a_b_c______"
    assert manager_mod._safe_filename_part("  name.  ") == "name"
    assert manager_mod._safe_filename_part("...") == ""


def test_notify_live_end_called_once_and_clears_file():
    """下播回调只在确有录制文件时触发一次，并清空运行态文件名。"""
    rt = RoomRuntime(room_id=1, vup="主播甲")
    rt.current_file = "live_20260101.jsonl"
    seen = []
    bus = EventBus()

    room_task_mod._notify_live_end(rt, lambda r, f: seen.append(f), bus)
    room_task_mod._notify_live_end(rt, lambda r, f: seen.append(f), bus)

    assert seen == ["live_20260101.jsonl"]
    assert rt.current_file == ""


def test_notify_live_end_swallows_callback_error():
    """回调抛错只写日志，不能把异常抛回录制协程。"""
    rt = RoomRuntime(room_id=1, vup="主播甲")
    rt.current_file = "live_20260101.jsonl"
    bus = EventBus()

    def boom(_rt, _fname):
        raise RuntimeError("渲染炸了")

    room_task_mod._notify_live_end(rt, boom, bus)
    assert rt.current_file == ""
    assert any("自动战报触发失败" in rec["msg"] for rec in bus.log_buffer)


def test_auto_report_generates_png(manager, tmp_path, monkeypatch):
    """开启开关后，后台生成函数把录制文件渲染成 PNG 落盘。"""
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)
    monkeypatch.setattr(report_mod, "enrich_online", lambda s, sess="": s)

    src_dir = manager.settings.records_dir / "主播甲"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "live_20260101.jsonl"
    _write_session(src)

    out_dir = tmp_path / "reports"
    manager.settings.auto_report = True
    manager.settings.report_dir = str(out_dir)

    rt = RoomRuntime(room_id=1, vup="主播甲")
    asyncio.run(manager._generate_auto_report(rt, src.name))

    files = list(out_dir.glob("*.png"))
    assert len(files) == 1
    assert files[0].read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_auto_report_name_not_overwritten(manager, tmp_path, monkeypatch):
    """同一秒内连续两次生成时追加序号，不覆盖已有战报。"""
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)
    monkeypatch.setattr(report_mod, "enrich_online", lambda s, sess="": s)

    src_dir = manager.settings.records_dir / "主播甲"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "live_20260101.jsonl"
    _write_session(src)

    out_dir = tmp_path / "reports"
    manager.settings.report_dir = str(out_dir)
    rt = RoomRuntime(room_id=1, vup="主播甲")
    asyncio.run(manager._generate_auto_report(rt, src.name))
    asyncio.run(manager._generate_auto_report(rt, src.name))

    assert len(list(out_dir.glob("*.png"))) == 2


def test_auto_report_switch_off_does_not_schedule(manager, monkeypatch):
    """开关关闭时下播回调直接返回，不创建后台任务。"""
    manager.settings.auto_report = False
    calls = []

    async def fake(rt, fname):
        calls.append(fname)

    monkeypatch.setattr(manager, "_generate_auto_report", fake)
    manager._schedule_auto_report(RoomRuntime(room_id=1, vup="主播甲"),
                                  "live_20260101.jsonl")
    assert calls == []


def test_auto_report_missing_file_only_logs(manager, tmp_path, monkeypatch):
    """录制文件缺失时只写日志，不创建目录、不抛异常。"""
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)
    out_dir = tmp_path / "reports"
    manager.settings.report_dir = str(out_dir)
    rt = RoomRuntime(room_id=1, vup="主播甲")

    asyncio.run(manager._generate_auto_report(rt, "missing.jsonl"))

    assert not out_dir.exists()
    assert any("自动战报跳过" in rec["msg"] for rec in manager.bus.log_buffer)


def test_open_report_folder_api(client, manager, os_side_effects, tmp_path):
    """打开战报目录接口由服务端配置派生，不接收前端路径。"""
    out_dir = tmp_path / "reports"
    manager.settings.report_dir = str(out_dir)
    r = client.post("/api/report/open-folder")
    assert r.status_code == 200
    assert os_side_effects["reveal"] == out_dir.resolve()
