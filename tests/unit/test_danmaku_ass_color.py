"""普通弹幕颜色与透明度标签：字符串回归 + 一次真实 libass 烧录。"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from recorder import media, video_recorder as vr
from recorder.danmaku_style import DanmakuStyle


START = 1_700_000_000.0


def _meta() -> dict:
    return {"start_ts": START, "end_ts": START + 60,
            "base": "live_color", "title": "颜色测试",
            "dims": {"w": 640, "h": 360}}


def _write_records(path: Path, rows: list[dict]) -> Path:
    records = [{"_type": "session_header", "title": "颜色测试"}]
    records.extend(rows)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records),
        encoding="utf-8")
    return path


def _generate(tmp_path: Path, rows: list[dict], **style_kwargs) -> str:
    jsonl = _write_records(tmp_path / "records.jsonl", rows)
    style = DanmakuStyle(
        canvas_mode="manual", canvas_w=640, canvas_h=360,
        area_ratio=1.0, speed="slow", **style_kwargs)
    name = vr.generate_ass(jsonl, tmp_path / "out.ass", _meta(),
                           style=style, ffmpeg_info=None)
    assert name == "out.ass"
    return (tmp_path / name).read_text(encoding="utf-8")


def _dm(text: str, color: int = 0xFF0000, mode: int = 1, ts: float = START + 1):
    return {"_type": "danmaku", "ts": ts, "text": text,
            "color": color, "mode": mode}


def _dialogue(ass: str, text: str) -> str:
    return next(line for line in ass.splitlines()
                if line.startswith("Dialogue:") and text in line)


@pytest.mark.tc("TC-DSRCOL-I01")
@pytest.mark.parametrize("opacity,alpha", [
    (0.3, "B2"), (0.5, "80"), (0.7, "4D"), (1.0, "00"),
])
def test_scroll_color_and_alpha_are_separate(tmp_path, opacity, alpha):
    ass = _generate(tmp_path, [_dm("彩色滚动")], opacity=opacity)
    line = _dialogue(ass, "彩色滚动")
    assert "\\1c&H0000FF&" in line
    assert f"\\1a&H{alpha}&" in line
    assert not re.search(r"\\1c&H[0-9A-Fa-f]{8}", line)


@pytest.mark.tc("TC-DSRCOL-I02")
def test_color_switch_and_missing_color(tmp_path):
    colored = _dialogue(_generate(tmp_path, [_dm("保留原色")]), "保留原色")
    assert "\\1c&H0000FF&" in colored

    off_dir = tmp_path / "off"
    off_dir.mkdir()
    white = _dialogue(_generate(
        off_dir, [_dm("关闭彩色")], show_color=False), "关闭彩色")
    assert "\\1c&HFFFFFF&" in white

    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    row = _dm("老记录")
    row.pop("color")
    invalid = _dm("异常颜色")
    invalid["color"] = "not-a-color"
    legacy_ass = _generate(missing_dir, [row, invalid])
    legacy = _dialogue(legacy_ass, "老记录")
    bad = _dialogue(legacy_ass, "异常颜色")
    assert "\\1c&HFFFFFF&" in legacy
    assert "\\1c&HFFFFFF&" in bad

    zero_dir = tmp_path / "zero"
    zero_dir.mkdir()
    zero = _dialogue(_generate(
        zero_dir, [_dm("零颜色", 0)]), "零颜色")
    assert "\\1c&HFFFFFF&" in zero


@pytest.mark.tc("TC-DSRCOL-I03")
def test_scroll_keeps_move_and_bgr_color(tmp_path):
    ass = _generate(tmp_path, [
        _dm("红色滚动", 0xFF0000),
        _dm("粉色滚动", 0xFF3FE3),
        _dm("青色滚动", 0x4FEDFF),
    ])
    expected = {
        "红色滚动": "\\1c&H0000FF&",
        "粉色滚动": "\\1c&HE33FFF&",   # #FF3FE3 → ASS BGR
        "青色滚动": "\\1c&HFFED4F&",
    }
    for text, color in expected.items():
        line = _dialogue(ass, text)
        assert "\\move(" in line
        assert color in line
        assert "\\1a&H00&" in line


@pytest.mark.tc("TC-DSRCOL-I04")
@pytest.mark.parametrize("mode,style_name,align", [
    (5, "FixedTop", "\\an8"),
    (4, "FixedBottom", "\\an2"),
])
def test_fixed_danmaku_color_alpha(tmp_path, mode, style_name, align):
    ass = _generate(tmp_path, [_dm("固定弹幕", 0x4FEDFF, mode)],
                    opacity=0.5)
    line = _dialogue(ass, "固定弹幕")
    assert f",{style_name}," in line
    assert align in line
    assert "\\1c&HFFED4F&" in line
    assert "\\1a&H80&" in line
    assert not re.search(r"\\1c&H[0-9A-Fa-f]{8}", line)


@pytest.mark.tc("TC-DSRCOL-I05")
def test_shift_ass_preserves_color_tags(tmp_path):
    ass_path = tmp_path / "session.ass"
    ass = _generate(tmp_path, [
        _dm("跨起点", 0xFF3FE3, ts=START + 5),
        _dm("起点后", 0x4FEDFF, ts=START + 20),
    ], opacity=0.5)
    ass_path.write_text(ass, encoding="utf-8")
    shifted = tmp_path / "shifted.ass"
    media.shift_ass(ass_path, shifted, 10.0)
    text = shifted.read_text(encoding="utf-8")
    assert "跨起点" in text and "起点后" in text
    for value in ("\\1c&HE33FFF&", "\\1c&HFFED4F&", "\\1a&H80&"):
        assert value in text
    assert not re.search(r"\\1c&H[0-9A-Fa-f]{8}", text)


@pytest.mark.tc("TC-DSRCOL-I07")
def test_libass_renders_semi_transparent_red(tmp_path):
    """八位 \\1c 在 libass 会回退白色，必须实际烧帧验证而不是只看文本。"""
    ff = media.find_ffmpeg()
    if not ff:
        pytest.skip("本机未检测到 ffmpeg，跳过实际烧录")
    ass = _generate(tmp_path, [_dm("红色", 0xFF0000, mode=5, ts=START)],
                    opacity=0.5)
    ass_path = tmp_path / "burn.ass"
    ass_path.write_text(ass, encoding="utf-8")
    src = tmp_path / "black.mp4"
    subprocess.run([
        ff["path"], "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=640x360:r=25:d=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
    ], check=True, capture_output=True, timeout=60)
    dst = tmp_path / "burned.mp4"
    media.burn_subtitle(ff, src, ass_path, dst, duration_hint=1)
    assert dst.is_file() and dst.stat().st_size > 0

    from PIL import Image
    frame = tmp_path / "frame.png"
    subprocess.run([
        ff["path"], "-hide_banner", "-loglevel", "error", "-y",
        "-ss", "0.5", "-i", str(dst), "-frames:v", "1", str(frame),
    ], check=True, capture_output=True, timeout=60)
    image = Image.open(frame).convert("RGB")
    # 顶部固定弹幕区域；只统计亮像素，避开纯黑背景与压缩噪点。
    crop = image.crop((0, 0, 640, 100))
    colors = crop.getcolors(maxcolors=640 * 100) or []
    bright = [(count, pixel) for count, pixel in colors
              if max(pixel) > 40]
    total = sum(count for count, _ in bright)
    assert total, "烧录帧顶部没有弹幕像素"
    red = sum(n * p[0] for n, p in bright) / total
    green = sum(n * p[1] for n, p in bright) / total
    blue = sum(n * p[2] for n, p in bright) / total
    assert red > green * 1.8 and red > blue * 1.8, (red, green, blue)
