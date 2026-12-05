"""SC 卡片布局：配置边界与 ASS 坐标、高度、字号回归。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from recorder import video_recorder as vr
from recorder.danmaku_style import DanmakuStyle, coerce_style


def _write_sc(tmp_path: Path, rows: list[dict]) -> Path:
    """写一场只含 SC 的同日 jsonl，时间从固定起点开始。"""
    path = tmp_path / "records.jsonl"
    start = 1_700_000_000.0
    records = [{"_type": "session_header", "title": "SC 布局测试"}]
    for i, text in enumerate(rows):
        records.append({
            "_type": "super_chat", "ts": start + i * 2,
            "text": text if isinstance(text, str) else text["text"],
            "uname_anon": f"观众{i}", "price_rmb": 100,
            "sc_time": 60,
            "sc_bg": "#1F7A52", "sc_fg": "#FFFFFF",
            "sc_price_color": "#42D392",
        })
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False)
                              for r in records), encoding="utf-8")
    return path


def _meta() -> dict:
    return {"start_ts": 1_700_000_000.0, "end_ts": 1_700_001_000.0,
            "base": "live_test", "title": "SC 布局", "dims": {"w": 1920, "h": 1080}}


def _generate(tmp_path: Path, style: DanmakuStyle, rows) -> str:
    jsonl = _write_sc(tmp_path, rows)
    ass = tmp_path / "out.ass"
    result = vr.generate_ass(jsonl, ass, _meta(), style=style, ffmpeg_info=None)
    assert result == "out.ass"
    return ass.read_text(encoding="utf-8")


def _rectangles(ass: str, start: str | None = None) -> list[tuple[int, int, int, int]]:
    """提取 SCDraw 背景矩形 m xl yt l xr yt l xr yb l xl yb。"""
    out = []
    pattern = re.compile(
        r"m (-?\d+) (-?\d+) l (-?\d+) \2 l \3 (-?\d+) l \1 \4")
    for line in ass.splitlines():
        if ",SCDraw," not in line or "\\p1" not in line or "1c&H" not in line:
            continue
        if start is not None and f"Dialogue: 2,{start}," not in line:
            continue
        # 强调条也是矩形，宽度只有几像素；只保留宽度 >100 的背景卡
        m = pattern.search(line)
        if m:
            xl, yt, xr, yb = map(int, m.groups())
            if xr - xl > 100:
                out.append((xl, yt, xr, yb))
    return out


@pytest.mark.tc("TC-SCL-B01")
def test_ass_uses_custom_position_width_and_font(tmp_path):
    """自定义 X/底边距/宽度/倍率落到 ASS 矩形与正文字号。"""
    style = DanmakuStyle(canvas_mode="manual", canvas_w=1920, canvas_h=1080,
                          sc_x=10, sc_bottom=8, sc_width=30,
                          sc_font_scale=1.5)
    ass = _generate(tmp_path, style, ["测试 SC"])
    rects = _rectangles(ass)
    assert len(rects) == 1
    xl, yt, xr, yb = rects[0]
    assert xl == 192 and xr == 768       # 左边距 10%，宽 30%
    assert yb == round(1080 * 0.92)
    assert 150 <= yb - yt <= 240
    assert "\\fs54" in ass               # S=39，正文 round(39*.92*1.5)=54


@pytest.mark.tc("TC-SCL-E04")
def test_ass_min_height_and_long_text(tmp_path):
    """最小高度生效；长文本不受六行截断，自然高度超过最小高度。"""
    long_text = "这是一条很长的醒目留言" * 12
    style = DanmakuStyle(canvas_mode="manual", canvas_w=1920, canvas_h=1080,
                          sc_x=56, sc_width=15, sc_min_height=5,
                          sc_font_scale=2.0)
    ass = _generate(tmp_path, style, [long_text])
    xl, yt, xr, yb = _rectangles(ass)[0]
    assert xr - xl == 288
    assert yb - yt > 54                  # 高于 5% 的最小高度
    assert yt == 0                        # 长卡从顶部开始，不生成负坐标
    body_match = re.search(r"\\fs(\d+)\\1c&H00FFFFFF&\\1a&H00&", ass)
    assert body_match and int(body_match.group(1)) >= 60
    body_text = ass.split(body_match.group(0), 1)[1].replace("\\N", "")
    assert "这是一条很长的醒目留言" in body_text

    tall = DanmakuStyle(canvas_mode="manual", canvas_w=1920, canvas_h=1080,
                         sc_width=30, sc_min_height=80)
    tall_ass = _generate(tmp_path, tall, ["短"])
    tall_rect = _rectangles(tall_ass)[0]
    assert tall_rect[3] - tall_rect[1] >= 864
    assert tall_rect[1] >= 0


@pytest.mark.tc("TC-SCL-I06")
def test_ass_stack_uses_each_actual_height(tmp_path):
    """两张不同正文长度的 SC 上推时按各自实际高度留间距。"""
    style = DanmakuStyle(canvas_mode="manual", canvas_w=1920, canvas_h=1080,
                          sc_x=50, sc_width=35)
    ass = _generate(tmp_path, style, ["短", "这是另一条很长的留言" * 8])
    # 第二张在 2 秒出现：旧卡最后一段与新卡同刻渲染，两者之间保留堆叠间距
    rects = sorted(_rectangles(ass, "0:00:02.00"), key=lambda r: r[3])
    assert len(rects) == 2
    old, new = rects
    assert new[1] - old[3] >= 10
    assert all(xr > xl and yb > yt for xl, yt, xr, yb in rects)
    assert all(0 <= xl < xr <= 1920 for xl, yt, xr, yb in rects)


@pytest.mark.tc("TC-SCL-E05")
def test_plain_sc_ignores_layout(tmp_path):
    """关闭卡片后仍生成 SCPlain 单行，不输出 SCDraw 卡片矩形。"""
    style = DanmakuStyle(canvas_mode="manual", canvas_w=1920, canvas_h=1080,
                          sc_card=False, sc_x=0, sc_width=80,
                          sc_min_height=80)
    ass = _generate(tmp_path, style, ["降级 SC"])
    assert ",SCPlain," in ass
    assert ",SCDraw," not in ass
    assert _rectangles(ass) == []


@pytest.mark.tc("TC-SCL-O01")
def test_ass_opacity_applies_to_all_card_layers(tmp_path):
    """SC 不透明度同时作用于底色、竖条、标题、正文和描边。"""
    full = _generate(tmp_path, DanmakuStyle(
        canvas_mode="manual", canvas_w=1920, canvas_h=1080), ["不透明度"])
    assert "\\1a&H26&" in full       # 背景原有 15% 透明
    assert "\\1a&H00&" in full

    root = tmp_path / "opacity"
    root.mkdir()
    ass = _generate(root, DanmakuStyle(
        canvas_mode="manual", canvas_w=1920, canvas_h=1080,
        sc_opacity=30), ["不透明度"])
    assert "\\1a&HB2&" in ass        # 文字/竖条：255*(1-.3)=178
    assert "\\3a&HB2&" in ass        # 标题与正文描边同步淡化
    assert "\\1a&HBE&" in ass        # 背景：255-round(255*.3*.85)=190

    plain_dir = tmp_path / "plain-opacity"
    plain_dir.mkdir()
    plain = _generate(plain_dir, DanmakuStyle(
        canvas_mode="manual", canvas_w=1920, canvas_h=1080,
        sc_card=False, sc_opacity=20), ["降级 SC"])
    assert ",SCPlain," in plain
    assert ",SCDraw," not in plain


def test_coerce_new_fields_and_legacy_defaults():
    """新字段允许小数；缺省值与旧配置兼容。"""
    st = coerce_style({"sc_x": 12.5, "sc_bottom": 0, "sc_width": 15,
                       "sc_min_height": 80, "sc_font_scale": 0.6,
                       "sc_opacity": 35})
    assert (st.sc_x, st.sc_bottom, st.sc_width) == (12.5, 0, 15)
    assert (st.sc_min_height, st.sc_font_scale) == (80, 0.6)
    assert st.sc_opacity == 35
    legacy = coerce_style({"speed": "fast"})
    assert legacy.sc_x == 56 and legacy.sc_font_scale == 1.0
    assert legacy.sc_opacity == 100
