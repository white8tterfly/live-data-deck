"""大航海（GUARD_BUY）录制与营收细分测试。

覆盖：消息解析与兜底、落盘与实时事件、礼物/大航海独立开关、分析与战报口径、
房间级覆盖与设置接口持久化，以及旧场次兼容。
"""
from __future__ import annotations

import json
import types

import pytest

from recorder import analysis as ana
from recorder import guard
from recorder import report as rpt
from recorder import room_task
from recorder.config import Settings, SettingsStore, coerce_room_overrides
from recorder.theme import ReportTheme, coerce_theme

T0 = 1_705_910_400.0  # 60 的整数倍，方便核对分钟营收桶


def _run_handle_message(monkeypatch, cmd: str, data: dict,
                        record_gifts=True, record_guards=True):
    written, emitted = [], []

    class _Bus:
        def emit(self, kind, payload):
            emitted.append((kind, payload))

    monkeypatch.setattr(room_task.storage, "ensure_out_file",
                        lambda *a, **k: "fake.jsonl")
    monkeypatch.setattr(room_task.storage, "append_record",
                        lambda f, rec, rt, kind: written.append((rec, kind)))
    rt = types.SimpleNamespace(room_id=1, vup="测试", counters={})
    payload = json.dumps({"cmd": cmd, "data": data}, ensure_ascii=False)
    room_task._handle_message(
        5, payload.encode(), session=None, rt=rt, state={}, bus=_Bus(),
        records_dir=None, weak_dir=None, salt="s",
        opts={"record_gifts": record_gifts, "record_guards": record_guards,
              "anonymize": False, "sanitize_text": True},
    )
    return written, emitted


def _write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
                    + "\n", encoding="utf-8")


def _mixed_rows():
    return [
        {"_type": "session_header", "room_id": 1, "vup": "主播甲",
         "anchor_name": "主播甲", "title": "营收测试", "live_status": 1},
        {"_type": "danmaku", "text": "来了", "uid_anon": "u1",
         "uname_anon": "观众", "ts": T0},
        {"_type": "super_chat", "text": "加油", "uid_anon": "u1",
         "uname_anon": "观众", "price_rmb": 100, "ts": T0 + 10},
        {"_type": "gift", "uid_anon": "u2", "uname_anon": "观众二",
         "gift_name": "棉花糖", "num": 1, "coin_type": "gold",
         "total_coin": 30000, "ts": T0 + 20},
        {"_type": "gift", "uid_anon": "u3", "uname_anon": "观众三",
         "gift_name": "辣条", "num": 5, "coin_type": "silver",
         "total_coin": 500, "ts": T0 + 21},
        {"_type": "guard", "uid_anon": "u4", "uname_anon": "舰长",
         "guard_level": 3, "guard_name": "舰长", "num": 1,
         "price": 198000, "total_coin": 198000, "ts": T0 + 30},
    ]


# 解析

def test_decode_guard_basic():
    """标准 GUARD_BUY：金瓜子单价 × 数量，字段齐全。"""
    g = guard.decode_guard_data({
        "uid": 9, "username": "阿伟", "guard_level": 3, "num": 1,
        "price": 198000, "gift_name": "舰长"})
    assert g == {"uid": 9, "uname": "阿伟", "guard_level": 3,
                 "guard_name": "舰长", "num": 1, "price": 198000,
                 "total_coin": 198000}


def test_decode_guard_missing_price_falls_back():
    """缺 price 时按等级标价兜底；num > 1 时合计乘数量。"""
    g = guard.decode_guard_data({"guard_level": 2, "num": 2})
    assert g["guard_name"] == "提督"
    assert g["price"] == 1998000 and g["total_coin"] == 3996000


def test_decode_guard_rmb_price_is_normalized():
    """少数报文把 price 当人民币下发（198），自动换算成金瓜子。"""
    g = guard.decode_guard_data({"guard_level": 3, "price": 198})
    assert g["price"] == 198000 and g["total_coin"] == 198000


@pytest.mark.parametrize("data", [
    None, {}, {"guard_level": 0}, {"guard_level": 9},
    {"guard_level": "x"}, [],
])
def test_decode_guard_bad_payload_returns_none(data):
    """无有效等级或非对象一律返回 None，不抛异常。"""
    assert guard.decode_guard_data(data) is None


def test_decode_guard_non_numeric_fields():
    """price / num / uid 非数字不抛异常，走默认与兜底。"""
    g = guard.decode_guard_data({"guard_level": 1, "price": "bad",
                                 "num": "x", "uid": "y"})
    assert g["uid"] == 0 and g["num"] == 1
    assert g["price"] == 19980000 and g["total_coin"] == 19980000


# 录制

def test_handle_message_guard_records_and_emits(monkeypatch):
    """GUARD_BUY 落盘为 _type=guard，并推送 kind=guard 实时事件。"""
    written, emitted = _run_handle_message(
        monkeypatch, "GUARD_BUY",
        {"uid": 7, "username": "舰长大人", "guard_level": 3, "num": 1,
         "price": 198000, "gift_name": "舰长"})
    assert len(written) == 1
    rec, kind = written[0]
    assert kind == "guard" and rec["_type"] == "guard"
    assert rec["guard_level"] == 3 and rec["guard_name"] == "舰长"
    assert rec["price"] == 198000 and rec["total_coin"] == 198000
    assert rec["uname_anon"] == "舰长大人"
    assert emitted and emitted[0][0] == "danmaku"
    payload = emitted[0][1]
    assert payload["kind"] == "guard" and payload["price"] == 198.0
    assert "舰长" in payload["text"]


def test_handle_message_guard_off_writes_nothing(monkeypatch):
    """关闭大航海开关不落盘、不推送；同时礼物开关不受影响。"""
    written, emitted = _run_handle_message(
        monkeypatch, "GUARD_BUY", {"guard_level": 3, "price": 198000},
        record_guards=False)
    assert written == [] and emitted == []

    written, _ = _run_handle_message(
        monkeypatch, "GUARD_BUY", {"guard_level": 3, "price": 198000},
        record_gifts=False, record_guards=True)
    assert len(written) == 1 and written[0][1] == "guard"


def test_handle_message_gift_off_does_not_block_guard(monkeypatch):
    """关闭礼物录制时大航海照常记录，两个开关彼此独立。"""
    written, _ = _run_handle_message(
        monkeypatch, "GUARD_BUY", {"guard_level": 3, "price": 198000},
        record_gifts=False, record_guards=True)
    assert len(written) == 1
    assert _run_handle_message(
        monkeypatch, "GUARD_BUY", {"guard_level": 99}, record_guards=True
    )[0] == []


# 统计与战报

def test_analysis_revenue_breakdown(tmp_path):
    """分析页总营收 = SC + 金礼物 + 大航海，三项分列；银瓜子不计。"""
    jl = tmp_path / "live.jsonl"
    _write_jsonl(jl, _mixed_rows())
    d = ana.analyze_files([jl])
    t = d["totals"]
    assert t["sc_amount"] == 100
    assert t["gift_amount"] == 30 and t["gift"] == 2
    assert t["guard_amount"] == 198 and t["guard"] == 1
    assert t["revenue"] == 328


def test_report_revenue_breakdown_and_series(tmp_path):
    """战报汇总同口径，营收曲线分钟桶合并大航海金额。"""
    jl = tmp_path / "live.jsonl"
    _write_jsonl(jl, _mixed_rows())
    s = rpt.summarize_file(jl)
    assert s["sc_amount"] == 100 and s["sc_count"] == 1
    assert s["gift_amount"] == 30 and s["gift_count"] == 2
    assert s["guard_amount"] == 198 and s["guard_count"] == 1
    assert s["revenue"] == 328
    assert len(s["rev_series"]) == 1
    assert s["rev_series"][0][1] == 328
    assert s["rev_peak"] == 328


def test_report_cards_include_sc_gift_guard(tmp_path):
    """静态战报指标卡分别列出总营收 / SC / 金礼物 / 大航海。"""
    jl = tmp_path / "live.jsonl"
    _write_jsonl(jl, _mixed_rows())
    s = rpt.summarize_file(jl)
    cards = {c[0]: c for c in rpt._card_defs(s)}
    assert cards["revenue"][1] == "总营收" and "328" in cards["revenue"][2]
    assert cards["sc"][1] == "SC 条数 / 金额" and "100" in cards["sc"][2]
    assert cards["gift"][1] == "金礼物营收" and "30" in cards["gift"][2]
    assert cards["guard"][1] == "大航海营收" and "198" in cards["guard"][2]


def test_old_file_compatible(tmp_path):
    """仅含 SC / gift 的历史文件照常统计，guard 为 0 不报错。"""
    jl = tmp_path / "live_old.jsonl"
    rows = [r for r in _mixed_rows() if r["_type"] != "guard"]
    _write_jsonl(jl, rows)
    s = rpt.summarize_file(jl)
    assert s["guard_amount"] == 0 and s["guard_count"] == 0
    assert s["revenue"] == 130
    d = ana.analyze_files([jl])
    assert d["totals"]["guard"] == 0 and d["totals"]["guard_amount"] == 0
    assert d["totals"]["revenue"] == 130


def test_theme_guard_card_default_and_coerce():
    """主题新增 card_guard 默认开启；旧配置缺字段自动补齐，可显式关闭。"""
    assert ReportTheme().card_guard is True
    th = coerce_theme({"card_guard": False}, ReportTheme())
    assert th.card_guard is False and "guard" not in th.active_cards()
    assert "guard" in ReportTheme().active_cards()
    assert coerce_room_overrides({"record_guards": None}) == {
        "record_guards": None}


def test_ecg_and_animated_report_include_guard(tmp_path):
    """高能 ECG 与大航海指标、动态战报内嵌 summary / 卡片标签都能带上大航海。"""
    from recorder import highlights as hl
    from recorder.animated_report import render_html

    jl = tmp_path / "live.jsonl"
    _write_jsonl(jl, _mixed_rows())
    ecg = hl.build_ecg(jl, {"start_ts": T0, "end_ts": T0 + 60})
    assert ecg["totals"]["guard"] == 1
    assert ecg["totals"]["guard_amount"] == 198.0
    assert any(p["guard"] == 1 for p in ecg["series"])
    # 没有大航海的场次不把 guard 列为缺失信号，避免缺省提示噪声
    assert "guard" not in ecg["missing"]

    s = rpt.summarize_file(jl)
    html = render_html(s, ReportTheme(), embed_cover=False).decode("utf-8")
    assert '"guard_count":1' in html.replace(" ", "")
    assert '"guard_amount":198.0' in html.replace(" ", "")
    assert "大航海营收" in html


def test_settings_guard_default_and_persist(isolated_paths):
    """record_guards 默认开启，关闭保存后从磁盘读回仍为 False。"""
    assert Settings().record_guards is True
    store = SettingsStore()
    store.update({"record_guards": False})
    assert SettingsStore().settings.record_guards is False


def test_api_settings_and_room_guard_override(client):
    """接口：全局开关可保存；房间覆盖可设为关并读取，恢复跟随全局为 null。"""
    r = client.put("/api/settings", json={"record_guards": False})
    assert r.status_code == 200 and r.json()["record_guards"] is False

    client.post("/api/targets", json={"room_id": 2001, "vup": "主播甲"})
    r = client.put("/api/targets/2001",
                   json={"overrides": {"record_guards": False}})
    assert r.status_code == 200 and r.json()["record_guards"] is False
    targets = client.get("/api/targets").json()["targets"]
    ov = next(t for t in targets if t["room_id"] == 2001)["overrides"]
    assert ov["record_guards"] is False

    r = client.put("/api/targets/2001",
                   json={"overrides": {"record_guards": None}})
    assert r.status_code == 200 and r.json()["record_guards"] is None
