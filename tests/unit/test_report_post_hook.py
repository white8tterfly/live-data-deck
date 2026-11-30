"""自动战报后置脚本：配置往返、占位符替换与执行日志。

子进程只用 cmd 内建命令，不依赖外部程序；自动战报接线用例会真实渲染一张小战报。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from recorder import manager as manager_mod
from recorder import report as report_mod
from recorder.config import Settings, SettingsStore
from recorder.models import RoomRuntime


def _write_session(path: Path) -> None:
    """写一份能出战报的最小录制文件。"""
    rows = [
        {"_type": "session_header", "room_id": 1, "vup": "主播甲",
         "anchor_name": "主播甲", "title": "脚本测试场", "live_status": 1,
         "collected_at": "2026-01-01T00:00:00+00:00"},
        {"_type": "danmaku", "text": "第一条", "uid_anon": "0123456789abcdef",
         "uname_anon": "观众A", "ts": 1735660800.0},
        {"_type": "super_chat", "text": "支持", "uid_anon": "0123456789abcdef",
         "uname_anon": "观众A", "price_rmb": 30, "ts": 1735660900.0},
        {"_type": "popularity", "ts": 1735660910.0, "popularity": 1234},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def _new_rt() -> RoomRuntime:
    return RoomRuntime(room_id=1, vup="主播甲")


def _messages(manager) -> list[str]:
    return [rec["msg"] for rec in manager.bus.log_buffer]


def test_report_hook_default_off(isolated_paths):
    """新字段默认空，即不执行任何脚本。"""
    assert Settings().report_hook_cmd == ""


def test_report_hook_settings_roundtrip(isolated_paths):
    """命令原样保存（保留引号与占位符），重新加载与公开配置一致。"""
    cmd = 'python "D:\\流水线\\pipeline.py" --png "{png}"'
    saved = SettingsStore().update({"report_hook_cmd": f"  {cmd}  "})

    assert saved.report_hook_cmd == cmd
    assert SettingsStore().settings.report_hook_cmd == cmd
    assert saved.public_dict()["report_hook_cmd"] == cmd


def test_render_hook_command_replaces_png():
    """{png} 替换为绝对路径，引号与其它参数保持原样。"""
    png = Path(r"C:\战报 目录\report_x.png")

    cmd = manager_mod._render_hook_command(
        'python "x.py" --png "{png}" --fast', png)

    assert cmd == 'python "x.py" --png "C:\\战报 目录\\report_x.png" --fast'


def test_hook_success_logs_output(manager):
    """退出码 0：日志记录开始与完成，并带输出尾部。"""
    manager.settings.report_hook_cmd = "cmd /c echo hook-ok"

    asyncio.run(manager._run_report_hook(_new_rt(), Path("x.png")))

    msgs = _messages(manager)
    assert any("战报脚本开始执行" in m for m in msgs)
    assert any("战报脚本执行完成" in m and "hook-ok" in m for m in msgs)


def test_hook_failure_logs_warning(manager):
    """非 0 退出码只记 warning，不抛异常。"""
    manager.settings.report_hook_cmd = "cmd /c exit 3"

    asyncio.run(manager._run_report_hook(_new_rt(), Path("x.png")))

    assert any("战报脚本执行失败" in m and "3" in m for m in _messages(manager))


def test_hook_receives_png_path(manager, tmp_path):
    """命令里的 {png} 实测被替换成战报文件路径。"""
    png = tmp_path / "战报 一.png"
    png.write_bytes(b"x")
    manager.settings.report_hook_cmd = "cmd /c echo {png}"

    asyncio.run(manager._run_report_hook(_new_rt(), png))

    assert any(str(png) in m for m in _messages(manager))


def test_hook_output_utf8_decoded(manager, tmp_path):
    """脚本输出 UTF-8 字节时，日志按 UTF-8 解码，不出现 GBK 乱码。"""
    script = tmp_path / "hook_utf8.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write('战报输出：成功'.encode('utf-8'))\n",
        encoding="utf-8")
    manager.settings.report_hook_cmd = f'"{sys.executable}" "{script}"'

    asyncio.run(manager._run_report_hook(_new_rt(), Path("x.png")))

    msgs = _messages(manager)
    assert any("战报输出：成功" in m for m in msgs)
    assert not any("鎴" in m or "锟" in m for m in msgs)


def test_decode_hook_output_falls_back_on_invalid_utf8():
    """非 UTF-8 字节不抛异常，仍能解出其中可读的 ASCII 部分。"""
    text = manager_mod._decode_hook_output(b"\xff\xfe\x00abc")
    assert "abc" in text


def test_hook_empty_command_skips(manager):
    """空白命令直接返回，不启动进程也不写日志。"""
    manager.settings.report_hook_cmd = "   "

    asyncio.run(manager._run_report_hook(_new_rt(), Path("x.png")))

    assert not any("战报脚本" in m for m in _messages(manager))


def test_auto_report_calls_hook_with_saved_png(manager, tmp_path, monkeypatch):
    """自动战报落盘后调用钩子，传入的是刚生成的 PNG 路径。"""
    monkeypatch.setattr(manager_mod, "AUTO_REPORT_SETTLE_SEC", 0)
    monkeypatch.setattr(report_mod, "enrich_online", lambda s, sess="": s)
    src_dir = manager.settings.records_dir / "主播甲"
    src_dir.mkdir(parents=True, exist_ok=True)
    src = src_dir / "live_20260101_1200.jsonl"
    _write_session(src)
    manager.settings.report_dir = str(tmp_path / "reports")
    seen = []

    async def fake_hook(rt, png):
        seen.append(Path(png))

    monkeypatch.setattr(manager, "_run_report_hook", fake_hook)

    asyncio.run(manager._generate_auto_report(_new_rt(), src.name))

    assert len(seen) == 1
    assert seen[0].exists()
    assert seen[0].suffix == ".png"
