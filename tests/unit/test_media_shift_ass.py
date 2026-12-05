"""切片 ASS 时间轴平移：跨越切点的滚动弹幕要保留原轨迹位置。"""
from __future__ import annotations

import re

import pytest

from recorder import media as media_mod

_MOVE_RE = re.compile(
    r"\\move\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,"
    r"\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)")


def _ass_time(sec: float) -> str:
    """测试用秒数生成 ASS 厘秒时间戳。"""
    cs = round(sec * 100)
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _line(start: float, end: float, text: str, style: str = "Danmaku") -> str:
    return (f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},"
            f"{style},,0,0,0,,{text}\n")


def _dialogues(path) -> list[list[str]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Dialogue:"):
            rows.append(line.split(",", 9))
    return rows


def _move(text: str) -> tuple[float, float, float, float]:
    m = _MOVE_RE.search(text)
    assert m, text
    return tuple(float(v) for v in m.groups())


@pytest.mark.tc("TC-CLIPEP-I01", "TC-CLIPEP-I02", "TC-CLIPEP-I03",
                 "TC-CLIPEP-E01")
def test_shift_ass_preserves_motion_across_cut(tmp_path):
    """切点前已入场的弹幕按已播放比例重算起点；未来弹幕与固定定位不改坐标。"""
    src = tmp_path / "session.ass"
    dst = tmp_path / "clip.ass"
    src.write_text(
        "[Script Info]\n"
        + _line(8, 17, r"{\an7\move(1920,100,-100,100)\1c&HFFFFFF&}跨点")
        + _line(12, 21, r"{\an7\move(1920,140,-100,140)}未来")
        + _line(8, 13, r"{\an8\pos(960,50)}顶部固定", "FixedTop")
        + _line(8, 17, r"{\p1\an7\pos(0,0)}m 100 100 l 200 100", "SCDraw")
        + _line(1, 9, r"{\move(1920,180,-100,180)}已过期")
        , encoding="utf-8")

    media_mod.shift_ass(src, dst, 10.0)
    rows = _dialogues(dst)

    assert len(rows) == 4
    cross, future, fixed, sc = rows
    assert cross[1:3] == ["0:00:00.00", "0:00:07.00"]
    x1, y1, x2, y2 = _move(cross[9])
    ratio = (10 - 8) / (17 - 8)
    assert x1 == pytest.approx(1920 + (-100 - 1920) * ratio, abs=0.11)
    assert (y1, x2, y2) == (100.0, -100.0, 100.0)

    assert future[1:3] == ["0:00:02.00", "0:00:11.00"]
    assert _move(future[9]) == (1920.0, 140.0, -100.0, 140.0)

    assert fixed[1:3] == ["0:00:00.00", "0:00:03.00"]
    assert r"\pos(960,50)" in fixed[9]
    assert r"\move" not in fixed[9]
    assert sc[1:3] == ["0:00:00.00", "0:00:07.00"]
    assert r"\p1" in sc[9] and r"\pos(0,0)" in sc[9]


@pytest.mark.tc("TC-CLIPEP-E02")
def test_shift_ass_zero_offset_copies_file(tmp_path):
    """非正偏移直接复制，避免无谓重写。"""
    src = tmp_path / "src.ass"
    dst = tmp_path / "dst.ass"
    content = "[Script Info]\n" + _line(1, 9, "原样")
    src.write_text(content, encoding="utf-8")

    media_mod.shift_ass(src, dst, 0)
    assert dst.read_text(encoding="utf-8") == content


@pytest.mark.tc("TC-CLIPEP-E03")
def test_shift_ass_bad_move_keeps_text(tmp_path):
    """move 坐标无法解析时仍平移时间，文本保持原样，不中断其它行。"""
    src = tmp_path / "bad.ass"
    dst = tmp_path / "out.ass"
    bad = r"{\move(1920,100,oops,100)}坏坐标"
    good = r"{\move(1920,120,-100,120)}正常"
    src.write_text(_line(8, 17, bad) + _line(8, 17, good), encoding="utf-8")

    media_mod.shift_ass(src, dst, 10.0)
    rows = _dialogues(dst)
    assert len(rows) == 2
    assert bad in rows[0][9]
    assert _move(rows[1][9])[0] != 1920.0
