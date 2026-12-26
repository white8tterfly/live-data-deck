"""战报营收明细与总和测试：静态战报四列明细与动态战报营收幕明细。"""
from __future__ import annotations

from recorder import report as rpt
from recorder.animated_report import render_html
from recorder.theme import ReportTheme


def _summary(**over):
    s = {
        "title": "营收测试", "anchor": "主播甲", "vup": "主播甲", "room_id": 1,
        "date": "2026-12-26 20:00", "span_sec": 600,
        "danmaku": 100, "users": 20,
        "sc_count": 1, "sc_amount": 100.0,
        "gift_count": 2, "gift_amount": 30.0,
        "guard_count": 1, "guard_amount": 198.0,
        "revenue": 328.0,
    }
    s.update(over)
    return s


def test_static_breakdown_items_include_all_and_total():
    """静态战报明细四列：SC / 金礼物 / 大航海的数量与金额，末列为高亮总营收。"""
    items = rpt._rev_breakdown_items(_summary())
    assert [it[0] for it in items] == ["SC", "金礼物", "大航海", "总营收"]
    assert items[0][1] == "1 条 · ¥100"
    assert items[1][1] == "2 件 · ¥30"
    assert items[2][1] == "1 笔 · ¥198"
    assert items[3][1] == "¥328" and items[3][2] is True


def test_static_breakdown_old_summary_defaults_zero():
    """旧 summary 缺大航海 / 金额字段时按 0 展示，不报错。"""
    items = rpt._rev_breakdown_items({"title": "旧场次"})
    assert items[2][1] == "0 笔 · ¥0"
    assert items[3][1] == "¥0"


def test_static_render_with_revenue_detail(tmp_path):
    """含三类营收的静态战报可正常绘制（营收区块含明细条）。"""
    rows = [
        {"_type": "session_header", "room_id": 1, "vup": "主播甲",
         "anchor_name": "主播甲", "title": "营收测试", "live_status": 1},
        {"_type": "danmaku", "text": "来了", "uid_anon": "u1",
         "uname_anon": "观众", "ts": 1705910400.0},
        {"_type": "super_chat", "text": "加油", "uid_anon": "u1",
         "uname_anon": "观众", "price_rmb": 100, "ts": 1705910410.0},
        {"_type": "gift", "uid_anon": "u2", "uname_anon": "观众二",
         "gift_name": "棉花糖", "num": 1, "coin_type": "gold",
         "total_coin": 30000, "ts": 1705910420.0},
        {"_type": "guard", "uid_anon": "u3", "uname_anon": "舰长",
         "guard_level": 3, "guard_name": "舰长", "num": 1,
         "price": 198000, "total_coin": 198000, "ts": 1705910430.0},
    ]
    jl = tmp_path / "live.jsonl"
    jl.write_text("\n".join(__import__("json").dumps(r, ensure_ascii=False)
                            for r in rows) + "\n", encoding="utf-8")
    s = rpt.summarize_file(jl)
    assert s["revenue"] == 328
    out = tmp_path / "report.png"
    rpt.render_png(s, out)
    assert out.exists() and out.stat().st_size > 10000


def test_animated_revenue_scene_has_breakdown(tmp_path):
    """动态战报模板包含四列明细绘制、总营收高亮与空值兜底。"""
    summary = _summary(rev_series=[[1705910400.0, 328.0], [1705910460.0, 0.0]])
    html = render_html(summary, ReportTheme(), embed_cover=False).decode("utf-8")
    assert "function drawRevenueBreakdown" in html
    assert "function revBreakdownItems" in html
    assert "大航海" in html and "总营收" in html
    assert "guard_count || 0" in html and "summary.revenue || 0" in html
    assert "top: 316 * U" in html
